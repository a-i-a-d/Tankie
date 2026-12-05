#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Tankie Pi UI — idempotent installer (issue #197)
#
# Installs the UI system-wide, like the serial bridge (setup-serial.sh):
#   * venv    -> /usr/local/lib/tankie/ui-venv (PEP 668: no system pip)
#   * package -> /usr/local/lib/tankie/ui      (tar copy, no __pycache__)
#   * config  -> /etc/tankie/ui.yaml           (installed only if absent)
#   * CLI     -> /usr/local/bin/tankie-ui      (set-password, serve)
#   * systemd unit tankie-ui.service (enable + restart)
#
# Safe to re-run. Credentials in the config are never overwritten; change the
# password with `tankie-ui set-password`.
#
# Usage (as root, e.g. from the repo checkout):
#   sudo bash raspberry_pi/ui/setup-ui.sh
#
# setup.sh calls this step non-fatally: a failure here does not stop the rest
# of the Pi setup.
# ---------------------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PI_SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"   # raspberry_pi/

RUN_USER="${TANKIE_USER:-pi}"
UI_LIB_DIR="/usr/local/lib/tankie"
UI_PKG_DIR="${UI_LIB_DIR}/ui"
UI_VENV="${UI_LIB_DIR}/ui-venv"
UI_CLI="/usr/local/bin/tankie-ui"
UI_CONF="/etc/tankie/ui.yaml"
UI_CONF_SRC="${PI_SRC_DIR}/conf/ui.yaml"
UI_UNIT_SRC="${SCRIPT_DIR}/tankie-ui.service"
UI_UNIT="/etc/systemd/system/tankie-ui.service"
UI_SERVICE="tankie-ui.service"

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

[ "$(id -u)" -eq 0 ] || die "run as root (sudo bash ${0##*/})"
# The UI service and the config tab run as ${RUN_USER}: without that user and
# group, ui.yaml would end up unreadable for the service. Fail here, loudly.
id -u "${RUN_USER}" >/dev/null 2>&1 || die "user ${RUN_USER} does not exist (set TANKIE_USER)"
getent group "${RUN_USER}" >/dev/null 2>&1 || die "group ${RUN_USER} does not exist: ui.yaml cannot be given to the UI service"
[ -f "${UI_UNIT_SRC}" ] || die "unit not found: ${UI_UNIT_SRC}"
[ -f "${UI_CONF_SRC}" ] || die "config template not found: ${UI_CONF_SRC}"
[ -f "${PI_SRC_DIR}/ui/__main__.py" ] || die "UI package not found in ${PI_SRC_DIR}/ui"

# --- 1. Python venv (python3-venv is needed on Bookworm) --------------------
log "preparing the UI virtualenv ${UI_VENV} …"
if [ ! -x "${UI_VENV}/bin/python" ]; then
  if ! python3 -m venv "${UI_VENV}" 2>/dev/null; then
    if command -v apt-get >/dev/null 2>&1; then
      apt-get update || warn "apt-get update failed"
      apt-get install -y --no-install-recommends python3-venv || warn "could not install python3-venv"
    fi
    python3 -m venv "${UI_VENV}" || die "could not create ${UI_VENV}"
  fi
fi
log "installing pinned UI requirements into the venv …"
"${UI_VENV}/bin/pip" install --quiet --disable-pip-version-check \
  -r "${PI_SRC_DIR}/ui/requirements.txt" \
  || die "pip install of ui/requirements.txt failed"

# --- 2. package copy -------------------------------------------------------
# Full replace of the package dir, so files removed from the repo go away too.
# The installer files stay in the checkout.
log "installing the UI package to ${UI_PKG_DIR} …"
mkdir -p "${UI_LIB_DIR}"
rm -rf "${UI_PKG_DIR}"
tar -C "${PI_SRC_DIR}" \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' \
  --exclude='setup-ui.sh' --exclude='tankie-ui.service' \
  -cf - ui | tar -C "${UI_LIB_DIR}" -xf -

# --- 3. config (install only if absent) ------------------------------------
mkdir -p "$(dirname "${UI_CONF}")"
if [ ! -f "${UI_CONF}" ]; then
  install -m 0600 -o "${RUN_USER}" -g "${RUN_USER}" "${UI_CONF_SRC}" "${UI_CONF}"
  log "config installed to ${UI_CONF} (default login until you run: tankie-ui set-password)"
else
  log "config already present at ${UI_CONF} (left untouched)"
fi
# The UI saves its own config (config tab, #199) and owns it, mode 0600: the
# file holds the password hash.
share_config_with_ui 0600 "${UI_CONF}" || exit 1

# --- 4. CLI wrapper --------------------------------------------------------
cat > "${UI_CLI}" <<CLI
#!/bin/sh
# Tankie UI CLI (issue #197): tankie-ui set-password | serve
# No cd: the caller's directory stays the working directory, so a relative
# --config path works. -P keeps that directory off sys.path, and PYTHONPATH
# makes the installed package importable.
export PYTHONPATH="${UI_LIB_DIR}"
exec "${UI_VENV}/bin/python" -P -m ui "\$@"
CLI
chmod 0755 "${UI_CLI}"
log "CLI -> ${UI_CLI}"

# --- 5. systemd unit -------------------------------------------------------
log "installing systemd unit ${UI_SERVICE} …"
install -m 0644 "${UI_UNIT_SRC}" "${UI_UNIT}"
systemctl daemon-reload
systemctl enable "${UI_SERVICE}" >/dev/null 2>&1 || warn "could not enable ${UI_SERVICE}"
log "starting ${UI_SERVICE} …"
systemctl restart "${UI_SERVICE}" || warn "service failed to start (check: journalctl -u tankie-ui -n 50)"

# setup.sh prints one combined summary at its end and sets this to "deferred".
if [ "${TANKIE_SETUP_SUMMARY:-}" != "deferred" ]; then
  log "done. Useful commands:"
  log "  systemctl status tankie-ui"
  log "  journalctl -u tankie-ui -f"
  log "  sudo tankie-ui set-password     # change the login (then restart the service)"
fi
