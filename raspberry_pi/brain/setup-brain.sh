#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Tankie AI brain — idempotent installer (issue #191, #69 T12)
#
# Installs the brain system-wide, the same way setup-serial.sh installs the
# serial bridge, so the runtime does not depend on the repo checkout location:
#   * apt dependency: python3-venv (Raspberry Pi OS is PEP 668 "externally
#     managed", so pip never installs into the system Python; a venv is used)
#   * package -> /usr/local/lib/tankie/brain/   (copied, no __pycache__)
#   * Python deps -> /usr/local/lib/tankie/venv (requirements.txt, pip)
#   * state + data dirs (/var/lib/tankie, /var/lib/tankie/brain)
#   * config -> /etc/tankie/brain.yaml (install only if absent;
#     pass --reset-config to replace it, with a backup named <file>.bak.XXXXXX)
#   * systemd unit (enable; started only when its prerequisites are present)
#
# Safe to re-run: every step is idempotent. Re-running after a code change
# re-copies the package; a running brain is restarted only when started here.
#
# Usage (run as root, e.g. from the repo checkout):
#   sudo bash setup-brain.sh
#   sudo bash setup-brain.sh --reset-config   # replace config from the template
#
# The unit runs as the `pi` user (same as tankie-serial.service).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

RUN_USER="${TANKIE_USER:-pi}"
# DESTDIR is a staging root for the dry-run test (tests/pi_brain_install_dryrun.sh).
# Empty (the default) means the real system paths.
DESTDIR="${DESTDIR:-}"
LIB_DIR="${DESTDIR}/usr/local/lib/tankie"
PKG_DST="${LIB_DIR}/brain"
VENV_DIR="${LIB_DIR}/venv"
BRAIN_CONF="${DESTDIR}/etc/tankie/brain.yaml"
BRAIN_UNIT="${DESTDIR}/etc/systemd/system/tankie-brain.service"
UNIT_NAME="tankie-brain.service"
STATE_DIR="${DESTDIR}/var/lib/tankie"
BRAIN_DATA_DIR="${STATE_DIR}/brain"
# This directory IS the brain package (raspberry_pi/brain/__main__.py lives here).
PKG_SRC="${SCRIPT_DIR}"
REQ_SRC="${SCRIPT_DIR}/requirements.txt"
CONF_SRC="${SCRIPT_DIR}/../conf/brain.yaml"
UNIT_SRC="${SCRIPT_DIR}/tankie-brain.service"

# Config tab (Pi UI, #199): the UI runs as ${RUN_USER} and saves an editable
# file by writing a temp file in the same directory and renaming it over the
# target. So ${RUN_USER} needs write access to the directory, and the directory
# is sticky (1775): ${RUN_USER} can then only replace or remove files it owns.
# Root-owned files in /etc/tankie (mediamtx.yml, flash.env, backups) stay root
# and are not writable by ${RUN_USER}. Each editable file is owned by
# ${RUN_USER}. Idempotent: re-running the installer fixes existing files.
# TODO(#219): a root helper will replace this; then the UI needs no write access.
share_config_with_ui() {   # <file mode> <file>
  local mode="$1" file="$2" dir
  dir="$(dirname "${file}")"
  if ! getent group "${RUN_USER}" >/dev/null 2>&1; then
    warn "group ${RUN_USER} not found: cannot share ${file} with the config tab"
    return 1
  fi
  if ! { chgrp "${RUN_USER}" "${dir}" && chmod 1775 "${dir}"; }; then
    warn "could not set up ${dir} for the config tab"
    return 1
  fi
  if [ -f "${file}" ]; then
    if ! { chown "${RUN_USER}:${RUN_USER}" "${file}" && chmod "${mode}" "${file}"; }; then
      warn "could not hand ${file} to ${RUN_USER}"
      return 1
    fi
  fi
}
log()  { printf '\033[1;32m[setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[setup]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

# Accept --reset-config (forwarded by setup.sh). Unknown options are reported.
RESET_CONF=0
for arg in "$@"; do
  case "${arg}" in
    --reset-config) RESET_CONF=1 ;;
    *) warn "unknown option: ${arg}" ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  warn "this script should be run as root (setup.sh forwards it as root)"
fi

[ -f "${PKG_SRC}/__main__.py" ] || die "brain package not found: ${PKG_SRC}"
[ -f "${REQ_SRC}" ] || die "requirements.txt not found: ${REQ_SRC}"
[ -f "${CONF_SRC}" ] || die "brain.yaml template not found: ${CONF_SRC}"
[ -f "${UNIT_SRC}" ] || die "unit file not found: ${UNIT_SRC}"
id -u "${RUN_USER}" >/dev/null 2>&1 || die "user '${RUN_USER}' does not exist (set TANKIE_USER)"

# --- 1. venv support (apt) --------------------------------------------------
# python3-venv is not part of a minimal Raspberry Pi OS image.
if ! python3 -m venv --help >/dev/null 2>&1; then
  log "installing python3-venv …"
  if command -v apt-get >/dev/null 2>&1; then
    # A failed index refresh is not fatal: install from the existing lists.
    apt-get update || warn "apt-get update reported errors (continuing with the existing package lists)"
    if ! apt-get install -y --no-install-recommends python3-venv; then
      warn "apt-get install python3-venv failed"
    fi
  else
    warn "apt-get not found — install python3-venv manually"
  fi
fi

# --- 2. directories ---------------------------------------------------------
log "creating library, state and data directories …"
mkdir -p "${LIB_DIR}" "${STATE_DIR}" "${BRAIN_DATA_DIR}"
chown "${RUN_USER}:${RUN_USER}" "${STATE_DIR}" "${BRAIN_DATA_DIR}"

# --- 3. Python dependencies (venv, not the system Python) -------------------
# The venv is created once; pip is a no-op when requirements are satisfied.
log "installing Python dependencies into ${VENV_DIR} …"
if [ ! -x "${VENV_DIR}/bin/python" ]; then
  python3 -m venv "${VENV_DIR}" || die "could not create venv at ${VENV_DIR} (is python3-venv installed?)"
fi
"${VENV_DIR}/bin/python" -m pip install --quiet -r "${REQ_SRC}" \
  || die "installing ${REQ_SRC} into the venv failed"

# --- 4. package -------------------------------------------------------------
# Replace the copy wholesale so a removed module does not linger; __pycache__
# is never copied.
log "installing brain package to ${PKG_DST} …"
rm -rf "${PKG_DST}"
mkdir -p "${PKG_DST}"
# Only the Python package is copied: the installer's own files stay in the checkout.
(cd "${PKG_SRC}" && tar --exclude=__pycache__ --exclude=setup-brain.sh \
  --exclude=requirements.txt --exclude=tankie-brain.service -cf - .) | tar -C "${PKG_DST}" -xf -
chmod -R a+rX "${PKG_DST}"

# --- 5. config --------------------------------------------------------------
# The only place the brain config is handled (setup.sh does not back it up
# again). The backup name is made by mktemp (unique, created by root), so a second
# reset never overwrites the first backup, and no planted name is followed.
mkdir -p "$(dirname "${BRAIN_CONF}")"
log "installing brain configuration …"
if [ "${RESET_CONF}" -eq 1 ]; then
  if [ -f "${BRAIN_CONF}" ]; then
    BACKUP="$(mktemp "${BRAIN_CONF}.bak.XXXXXX")"   # O_EXCL, root: no predictable name
    cp -P --remove-destination -- "${BRAIN_CONF}" "${BACKUP}"   # -P: copy a symlink as a link, never its target
    if [ -f "${BACKUP}" ] && [ ! -L "${BACKUP}" ]; then chmod 0644 -- "${BACKUP}"; fi
    log "  existing config backed up to ${BACKUP}"
  fi
  install -m 0644 "${CONF_SRC}" "${BRAIN_CONF}"
  log "  replaced config with template (reset requested)"
else
  if [ ! -f "${BRAIN_CONF}" ]; then
    install -m 0644 "${CONF_SRC}" "${BRAIN_CONF}"
    log "  new config installed to ${BRAIN_CONF}"
  else
    log "  config already present at ${BRAIN_CONF} (left untouched; pass --reset-config to replace)"
  fi
fi
# Owned by ${RUN_USER} so the config tab can save it (see share_config_with_ui).
share_config_with_ui 0644 "${BRAIN_CONF}" || exit 1

# --- 6. systemd unit --------------------------------------------------------
log "installing systemd unit ${UNIT_NAME} …"
install -m 0644 "${UNIT_SRC}" "${BRAIN_UNIT}"
systemctl daemon-reload
systemctl enable "${UNIT_NAME}" >/dev/null 2>&1 || warn "could not enable ${UNIT_NAME}"

# --- 7. start (only when the prerequisites are present) --------------------
# The brain tolerates a missing LocalAI or camera, but starting it on a box
# without the bridge or the LocalAI server only produces error loops, so the
# installer starts it only when: the package imports, the bridge is active and
# LocalAI answers. Otherwise the unit stays enabled and starts at next boot
# (or after the prerequisites are fixed and setup is re-run).
PY_OK=0
if (cd "${LIB_DIR}" && "${VENV_DIR}/bin/python" -m brain --version >/dev/null 2>&1); then
  PY_OK=1
fi
BRIDGE_OK=0
if systemctl is-active --quiet tankie-serial.service; then
  BRIDGE_OK=1
fi
LOCALAI_OK=0
LOCALAI_URL=""
if [ "${PY_OK}" -eq 1 ] && command -v curl >/dev/null 2>&1; then
  LOCALAI_URL="$(cd "${LIB_DIR}" && "${VENV_DIR}/bin/python" -c \
    'import sys; from pathlib import Path; from brain.config import load_config; print(load_config(Path(sys.argv[1])).localai_base_url)' \
    "${BRAIN_CONF}" 2>/dev/null)" || LOCALAI_URL=""
  if [ -n "${LOCALAI_URL}" ]; then
    if curl -fsS --max-time 3 -o /dev/null "${LOCALAI_URL%/}/models"; then
      LOCALAI_OK=1
    fi
  fi
fi

if [ "${PY_OK}" -eq 1 ] && [ "${BRIDGE_OK}" -eq 1 ] && [ "${LOCALAI_OK}" -eq 1 ]; then
  log "starting ${UNIT_NAME} (restart applies the installed code and config) …"
  systemctl restart "${UNIT_NAME}" || warn "service failed to start (check: journalctl -u tankie-brain -n 50)"
else
  [ "${PY_OK}" -eq 1 ] || warn "brain package does not import — not started (check: ${VENV_DIR}/bin/python -m brain --version)"
  [ "${BRIDGE_OK}" -eq 1 ] || warn "tankie-serial is not active — ${UNIT_NAME} not started"
  [ "${LOCALAI_OK}" -eq 1 ] || warn "LocalAI not reachable at '${LOCALAI_URL:-unknown}' — ${UNIT_NAME} not started (it starts at boot once LocalAI is up)"
fi

# --- 8. verify --------------------------------------------------------------
log "verifying installation …"
if [ -f "${PKG_DST}/__main__.py" ] && [ -x "${VENV_DIR}/bin/python" ] && [ -f "${BRAIN_CONF}" ] && [ -f "${BRAIN_UNIT}" ]; then
  log "brain installed: package ${PKG_DST}, venv ${VENV_DIR}, config ${BRAIN_CONF}"
else
  warn "brain install incomplete — check ${PKG_DST}, ${VENV_DIR}, ${BRAIN_CONF}"
fi

# setup.sh prints one combined summary at its end and sets this to "deferred".
if [ "${TANKIE_SETUP_SUMMARY:-}" != "deferred" ]; then
  log "done. Useful commands:"
  log "  systemctl status tankie-brain"
  log "  systemctl restart tankie-brain   (after editing ${BRAIN_CONF})"
  log "  journalctl -u tankie-brain -f"
fi
