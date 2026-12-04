#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Dry run of raspberry_pi/brain/setup-brain.sh against a temp DESTDIR (issue #191).
#
# Runs the real installer twice with DESTDIR=<tmp> and stubs on PATH:
#   systemctl, curl      -> log the call, succeed
#   python3 -m venv DIR  -> creates a fake venv (no network, no pip)
#   <venv>/bin/python    -> fake: pip is a no-op, `-m brain --version` and the
#                           LocalAI URL lookup answer; the real python3 is used
#                           for every other python3 call.
# Asserts the package lands in the temp prefix (without installer files), the
# config is written once and then kept, and the second run is a no-op.
# Nothing outside the temp dir is written. Called by pi_install_check.sh.
set -euo pipefail
cd "$(dirname "$0")/.."   # repo root

fail() { echo "[brain_dryrun] FAIL: $*" >&2; exit 1; }
ok()   { printf '[brain_dryrun] OK  : %s\n' "$*"; }

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
BIN="${TMP}/bin"; ROOT="${TMP}/root"; LOG="${TMP}/calls.log"
mkdir -p "${BIN}" "${ROOT}/etc/systemd/system" "${ROOT}/etc/tankie"
REAL_PY="$(command -v python3)"
export DRYRUN_LOG="${LOG}" DRYRUN_REAL_PY="${REAL_PY}"
export DRYRUN_FAKE_PY="${TMP}/fake-venv-python"

cat > "${BIN}/systemctl" <<'EOF'
#!/bin/bash
echo "systemctl $*" >> "${DRYRUN_LOG}"
exit 0
EOF
cat > "${BIN}/curl" <<'EOF'
#!/bin/bash
echo "curl $*" >> "${DRYRUN_LOG}"
exit 0
EOF
cat > "${BIN}/python3" <<'EOF'
#!/bin/bash
# `python3 -m venv DIR` -> fake venv; anything else -> the real python3.
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  [ "$3" = "--help" ] && exit 0
  mkdir -p "$3/bin" && cp "${DRYRUN_FAKE_PY}" "$3/bin/python"
  exit 0
fi
exec "${DRYRUN_REAL_PY}" "$@"
EOF
cat > "${DRYRUN_FAKE_PY}" <<'EOF'
#!/bin/bash
echo "venv-python $*" >> "${DRYRUN_LOG}"
case "$1" in
  -m) case "$2" in
        pip) exit 0 ;;
        brain) echo "brain 0.0-dryrun"; exit 0 ;;
      esac ;;
  -c) echo "http://localai.test:8080/v1"; exit 0 ;;
esac
exit 1
EOF
chmod +x "${BIN}/systemctl" "${BIN}/curl" "${BIN}/python3" "${DRYRUN_FAKE_PY}"

run_installer() {
  env PATH="${BIN}:${PATH}" DESTDIR="${ROOT}" TANKIE_USER="$(id -un)" \
    bash raspberry_pi/brain/setup-brain.sh > "${TMP}/$1.out" 2>&1 \
    || { cat "${TMP}/$1.out" >&2; fail "setup-brain.sh run $1 exited non-zero"; }
}

PKG="${ROOT}/usr/local/lib/tankie/brain"
CONF="${ROOT}/etc/tankie/brain.yaml"

# --- run 1: fresh install ---------------------------------------------------
run_installer run1
[ -f "${PKG}/__main__.py" ] || fail "package not copied to ${PKG}"
[ -f "${PKG}/brain.py" ] || fail "brain.py missing from ${PKG}"
ok "package files land in the temp prefix (${PKG})"
for f in setup-brain.sh requirements.txt tankie-brain.service; do
  [ ! -e "${PKG}/${f}" ] || fail "installer file ${f} copied into the package"
done
[ -z "$(find "${PKG}" -name __pycache__)" ] || fail "__pycache__ copied into the package"
ok "installer files and __pycache__ stay out of the package"
[ -x "${ROOT}/usr/local/lib/tankie/venv/bin/python" ] || fail "venv not created"
[ -f "${ROOT}/etc/systemd/system/tankie-brain.service" ] || fail "unit not installed"
[ -f "${CONF}" ] || fail "config not installed"
[ -d "${ROOT}/var/lib/tankie/brain" ] || fail "data dir not created"
grep -q 'venv-python -m pip install' "${LOG}" \
  || fail "requirements were not installed into the venv"
grep -q 'systemctl restart tankie-brain.service' "${LOG}" \
  || fail "brain not started although bridge and LocalAI stubs are healthy"
ok "venv, unit, config, data dir created; deps installed; brain started"

# --- run 2: idempotent re-run keeps config and creates no backup ------------
echo "# dryrun-marker: operator edit" >> "${CONF}"
run_installer run2
grep -q 'dryrun-marker' "${CONF}" || fail "existing config was overwritten on re-run"
[ -z "$(find "$(dirname "${CONF}")" -name 'brain.yaml.*')" ] \
  || fail "re-run without --reset-config created a backup"
grep -q 'left untouched' "${TMP}/run2.out" || fail "re-run did not report the config as kept"
[ -f "${PKG}/__main__.py" ] || fail "package missing after re-run"
ok "re-run is idempotent: config kept, no backup, package still in place"

echo "[brain_dryrun] dry run passed (2 runs)"
