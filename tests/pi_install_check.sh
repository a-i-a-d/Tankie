#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Static CI guard for the Pi install stack (issue #53) — pure bash, no hardware.
#
# Ensures the Pi-side setup (mediamtx + serial bridge) can never regress
# to depending on a repo checkout path:
#   1. no file in the repo references a clone path (/home/pi/Tankie) or
#      the old /opt/mediamtx location;
#   2. the tankie-serial.service template only references system paths;
#   3. the serial-bridge config uses installed system paths;
#   4. the installers target the installed system locations;
#   5. mediamtx.service ExecStart matches the binary setup.sh installs;
#   6. the AI brain unit/installer (#191): paths, package source, exec bits,
#      and a dry run of setup-brain.sh against a temp DESTDIR.
#
# Pi UI (issue #197): unit directives, installer exec bit (disk and git
#      index), package entry point, config-only-if-absent, pip only in the venv.
#   8. serial bridge systemd watchdog (issue #194): Type=notify, WatchdogSec,
#      TimeoutStartSec, Restart=always, NotifyAccess=main, no --daemon in ExecStart.
#
# Fails (exit 1) on any violation.
set -euo pipefail
cd "$(dirname "$0")/.."   # repo root

fail() { echo "[pi_install_check] FAIL: $*" >&2; exit 1; }
ok()   { printf '[pi_install_check] OK  : %s\n' "$*"; }

# self-exclude: this script mentions the banned strings in its own comments
self_excl='pi_install_check.sh'
self_git_excl='\.git/'

# --- 1. no clone-path references in the repo --------------------------------
if grep -rn '/home/pi/Tankie' --include='*' . | grep -v -e "${self_git_excl}" -e "${self_excl}" | grep -q .; then
  fail "clone-path reference found:"
  grep -rn '/home/pi/Tankie' --include='*' . | grep -v -e "${self_git_excl}" -e "${self_excl}"
fi
ok "no /home/pi/Tankie references in the repo"

# The old /opt/mediamtx install location must not come back.
if grep -rn '/opt/mediamtx' --include='*' . | grep -v -e "${self_git_excl}" -e "${self_excl}" | grep -q .; then
  fail "/opt/mediamtx references found (issue #53 moved mediamtx to /usr/local):"
  grep -rn '/opt/mediamtx' --include='*' . | grep -v -e "${self_git_excl}" -e "${self_excl}"
fi
ok "no /opt/mediamtx references in the repo"

# --- 2. serial-bridge service template only uses system paths -----------------
UNIT=raspberry_pi/serial_bridge/tankie-serial.service
BRIDGE_PY=raspberry_pi/serial_bridge/bridge.py
grep -q 'ExecStart=/usr/bin/python3 /usr/local/lib/tankie/bridge.py' "${UNIT}" \
  || fail "tankie-serial.service ExecStart must reference /usr/local/lib/tankie/bridge.py"
grep -q 'ExecStart=.*--config /etc/tankie/serial_bridge.yaml' "${UNIT}" \
  || fail "tankie-serial.service must use --config /etc/tankie/serial_bridge.yaml"
grep -q 'WorkingDirectory=/var/lib/tankie' "${UNIT}" \
  || fail "tankie-serial.service WorkingDirectory must be /var/lib/tankie"
ok "tankie-serial.service references installed system paths only"

# --- 3. serial-bridge config is a template with system paths -------------------
CONF=raspberry_pi/conf/serial_bridge.yaml
grep -q 'state_file: /var/lib/tankie/state.json' "${CONF}" \
  || fail "serial_bridge.yaml state_file must be /var/lib/tankie/state.json"
grep -q 'socket_path: /run/tankie/bridge.sock' "${CONF}" \
  || fail "serial_bridge.yaml socket_path must be /run/tankie/bridge.sock"
ok "serial_bridge.yaml uses installed system paths"

# --- 4. installers target the installed system locations ----------------------
install_sh=raspberry_pi/serial_bridge/setup-serial.sh
grep -q '/usr/local/lib/tankie' "${install_sh}" \
  || fail "setup-serial.sh must install to /usr/local/lib/tankie"
grep -q '/usr/local/bin/tankie-serial' "${install_sh}" \
  || fail "setup-serial.sh must install CLI to /usr/local/bin/tankie-serial"
grep -q '/etc/tankie/serial_bridge.yaml' "${install_sh}" \
  || fail "setup-serial.sh must handle /etc/tankie/serial_bridge.yaml"
grep -q '/etc/systemd/system/tankie-serial.service' "${install_sh}" \
  || fail "setup-serial.sh must handle /etc/systemd/system/tankie-serial.service"
ok "setup-serial.sh targets the installed system locations"

setup_sh=raspberry_pi/setup.sh
grep -q 'SER_SETUP=' "${setup_sh}" \
  || fail "setup.sh must reference setup-serial.sh"
grep -q 'TANKIE_SER_DIR' "${setup_sh}" \
  || fail "setup.sh must define TANKIE_SER_DIR"
ok "setup.sh forwards to setup-serial.sh and defines TANKIE_SER_DIR"

# --- 5. mediamtx.service ExecStart must run the binary setup.sh installs ------
# setup.sh defines BIN="${INSTALL_DIR}/mediamtx" with INSTALL_DIR="...", so
# resolve BIN by substituting INSTALL_DIR (issue #155: ExecStart pointed at
# the directory, so systemd could not start mediamtx).
MTX_UNIT=raspberry_pi/mediamtx.service
install_dir="$(sed -n 's/^INSTALL_DIR="\([^"]*\)"$/\1/p' "${setup_sh}")"
bin_tpl="$(sed -n 's/^BIN="\([^"]*\)"$/\1/p' "${setup_sh}")"
if [ -z "${install_dir}" ] || [ -z "${bin_tpl}" ]; then
  fail "setup.sh must define INSTALL_DIR and BIN as plain quoted assignments"
fi
setup_bin="${bin_tpl//\$\{INSTALL_DIR\}/${install_dir}}"
exec_bin="$(sed -n 's|^ExecStart=\([^ ]*\).*$|\1|p' "${MTX_UNIT}")"
if [ "$(grep -c '^ExecStart=' "${MTX_UNIT}")" -ne 1 ]; then
  fail "mediamtx.service must have exactly one ExecStart= line"
fi
if [ -z "${exec_bin}" ]; then
  fail "mediamtx.service ExecStart must name a binary"
fi
if [ "${exec_bin}" != "${setup_bin}" ]; then
  fail "mediamtx.service ExecStart binary (${exec_bin}) must equal setup.sh BIN (${setup_bin})"
fi
ok "mediamtx.service ExecStart binary matches setup.sh BIN (${setup_bin})"

# --- 6. AI brain service + installer (issue #191) ------------------------------
BRAIN_UNIT=raspberry_pi/brain/tankie-brain.service
BRAIN_SETUP=raspberry_pi/brain/setup-brain.sh
[ -f "${BRAIN_UNIT}" ] || fail "${BRAIN_UNIT} is missing"
[ -f "${BRAIN_SETUP}" ] || fail "${BRAIN_SETUP} is missing"
[ -f raspberry_pi/conf/brain.yaml ] || fail "raspberry_pi/conf/brain.yaml (installed to /etc/tankie) is missing"

if [ "$(grep -c '^ExecStart=' "${BRAIN_UNIT}")" -ne 1 ]; then
  fail "tankie-brain.service must have exactly one ExecStart= line"
fi
grep -q '^ExecStart=/usr/local/lib/tankie/venv/bin/python -m brain$' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service ExecStart must run the installed venv: /usr/local/lib/tankie/venv/bin/python -m brain"
grep -q '^WorkingDirectory=/usr/local/lib/tankie$' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service WorkingDirectory must be /usr/local/lib/tankie (parent of the brain package)"
grep -q '^Environment=TANKIE_BRAIN_CONFIG=/etc/tankie/brain.yaml$' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must set TANKIE_BRAIN_CONFIG=/etc/tankie/brain.yaml"
grep -q '^Restart=always$' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must have Restart=always"
grep -q '^After=.*tankie-serial.service' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must start After=tankie-serial.service"
grep -q '^Wants=.*tankie-serial.service' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must Wants=tankie-serial.service"
grep -q '^After=.*network-online.target' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must start After=network-online.target (LocalAI)"
grep -q '^User=pi$' "${BRAIN_UNIT}" && grep -q '^Group=pi$' "${BRAIN_UNIT}" \
  || fail "tankie-brain.service must run as User=pi Group=pi (same as tankie-serial)"
ok "tankie-brain.service has the required directives and installed paths"

# The installer must write the venv, package, config and unit at the paths
# the unit refers to, and must never pip-install into the system Python (PEP 668).
grep -q 'LIB_DIR="${DESTDIR}/usr/local/lib/tankie"' "${BRAIN_SETUP}" \
  && grep -q 'VENV_DIR="${LIB_DIR}/venv"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must create the venv under /usr/local/lib/tankie/venv"
grep -q 'PKG_DST="${LIB_DIR}/brain"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must install the package to /usr/local/lib/tankie/brain"
grep -q 'BRAIN_CONF="${DESTDIR}/etc/tankie/brain.yaml"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must handle /etc/tankie/brain.yaml"
grep -q 'BRAIN_UNIT="${DESTDIR}/etc/systemd/system/tankie-brain.service"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must install /etc/systemd/system/tankie-brain.service"

# The package is the installer's own directory (#191 review): PKG_SRC pointing at
# a subdirectory made every install die on the __main__.py guard.
[ -f raspberry_pi/brain/__main__.py ] \
  || fail "raspberry_pi/brain/__main__.py is missing (the brain package entry point)"
grep -qx 'PKG_SRC="${SCRIPT_DIR}"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must set PKG_SRC=\"\${SCRIPT_DIR}\" (the package is its own directory)"
ok "brain package has __main__.py and setup-brain.sh copies its own directory"

# The installers are executed directly by setup.sh, so they must be executable
# on disk and in the git index (a 100644 entry fails with exit 126 under set -e).
for f in raspberry_pi/setup.sh raspberry_pi/serial_bridge/setup-serial.sh "${BRAIN_SETUP}"; do
  [ -x "${f}" ] || fail "${f} must be executable (chmod +x)"
done
if git rev-parse --git-dir >/dev/null 2>&1; then
  for f in raspberry_pi/setup.sh raspberry_pi/serial_bridge/setup-serial.sh "${BRAIN_SETUP}"; do
    mode="$(git ls-files -s -- "${f}" | awk '{print $1}')"
    if [ -z "${mode}" ]; then
      ok "${f} is not tracked yet: git index mode not checked"
    elif [ "${mode}" != "100755" ]; then
      fail "${f} is mode ${mode} in the git index; stage it executable: git update-index --chmod=+x ${f}"
    fi
  done
else
  ok "not a git checkout: git index mode check skipped"
fi
ok "installer scripts are executable on disk (and in the git index when tracked)"
grep -q 'python3 -m venv' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must install deps into a venv (python3 -m venv)"
if grep -E 'pip3? install' "${BRAIN_SETUP}" | grep -v -e 'VENV' -e '\${VENV_DIR}' | grep -q .; then
  fail "setup-brain.sh must only pip-install into the venv (PEP 668)"
fi
if grep -q -e 'break-system-packages' -e '--user' "${BRAIN_SETUP}"; then
  fail "setup-brain.sh must not use --break-system-packages or pip --user"
fi
ok "setup-brain.sh installs to the venv, package, config and unit paths used by the unit"

# Idempotency: the config is only written when absent, unless --reset-config,
# and that path makes exactly one backup. The venv is created only when missing.
grep -q 'if \[ ! -f "${BRAIN_CONF}" \]; then' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must install the config only when it is absent"
grep -q -- '--reset-config' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must accept --reset-config"
grep -q 'if \[ ! -x "${VENV_DIR}/bin/python" \]; then' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must create the venv only when it is missing"
[ "$(grep -c 'cp -P --remove-destination -- "${BRAIN_CONF}"' "${BRAIN_SETUP}")" -eq 1 ] \
  || fail "setup-brain.sh must back up the brain config exactly once"
grep -q 'set -euo pipefail' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must use set -euo pipefail"
grep -q 'systemctl enable "${UNIT_NAME}"' "${BRAIN_SETUP}" \
  || fail "setup-brain.sh must enable tankie-brain.service"
ok "setup-brain.sh is idempotent (config kept unless --reset-config, single backup)"

# setup.sh calls the brain installer like the serial bridge, forwards
# --reset-config, and does not back up the brain config itself (#176).
grep -q 'BRAIN_SETUP="${SCRIPT_DIR}/brain/setup-brain.sh"' "${setup_sh}" \
  || fail "setup.sh must reference brain/setup-brain.sh"
grep -q '"${BRAIN_SETUP}" "${BRAIN_SETUP_ARGS\[@\]}"' "${setup_sh}" \
  || fail "setup.sh must run setup-brain.sh with BRAIN_SETUP_ARGS"
grep -q 'BRAIN_SETUP_ARGS+=("--reset-config")' "${setup_sh}" \
  || fail "setup.sh must forward --reset-config to setup-brain.sh"
if grep -q 'cp .*brain\.yaml' "${setup_sh}"; then
  fail "setup.sh must not back up brain.yaml itself (setup-brain.sh does it once)"
fi
ok "setup.sh calls setup-brain.sh and forwards --reset-config"

# Execute the brain installer against a temp DESTDIR (stubbed systemctl/curl/venv).
bash tests/pi_brain_install_dryrun.sh || fail "AI brain installer dry run failed"
ok "setup-brain.sh dry run (two runs, temp DESTDIR) passed"

# --- 7. Pi UI (issue #197): unit, installer, package, config -----------------
UI_UNIT_FILE=raspberry_pi/ui/tankie-ui.service
UI_SETUP=raspberry_pi/ui/setup-ui.sh
UI_PKG=raspberry_pi/ui
for directive in \
    '^User=pi$' \
    '^Restart=always$' \
    '^After=.*tankie-serial\.service' \
    '^Wants=tankie-serial\.service' \
    '^Environment=TANKIE_UI_CONFIG=/etc/tankie/ui\.yaml$' \
    '^ExecStart=/usr/local/lib/tankie/ui-venv/bin/python -m ui$'; do
  grep -qE "${directive}" "${UI_UNIT_FILE}" \
    || fail "tankie-ui.service is missing directive matching: ${directive}"
done
ok "tankie-ui.service has the required unit directives"

[ -x "${UI_SETUP}" ] || fail "${UI_SETUP} must be executable on disk (chmod +x)"
ok "setup-ui.sh is executable on disk"

# Git records the mode too: a checkout without the exec bit in the index
# would install a non-executable installer. Skipped outside a git checkout
# and while the file is still untracked.
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  ls_line="$(git ls-files -s -- "${UI_SETUP}")"
  if [ -n "${ls_line}" ]; then
    case "${ls_line}" in
      100755\ *) ok "setup-ui.sh is mode 100755 in the git index" ;;
      *) fail "setup-ui.sh must be mode 100755 in git (got: ${ls_line%% *})" ;;
    esac
  else
    echo "[pi_install_check] SKIP: ${UI_SETUP} is not tracked by git yet (index mode not checked)"
  fi
fi

[ -f "${UI_PKG}/__main__.py" ] || fail "${UI_PKG}/__main__.py must exist (python3 -m ui)"
ok "the UI package has __main__.py"

# The Pi installs requirements.txt only: every line pinned with ==, and no
# test-only package in it. requirements-test.txt must include it.
UI_REQ=raspberry_pi/ui/requirements.txt
UI_REQ_TEST=raspberry_pi/ui/requirements-test.txt
unpinned="$(grep -vE '^[[:space:]]*(#|$)' "${UI_REQ}" | grep -v '==' || true)"
[ -z "${unpinned}" ] || fail "requirements.txt has unpinned lines: ${unpinned}"
if grep -qiE '^(pytest|httpx)==' "${UI_REQ}"; then
  fail "requirements.txt must not contain test-only packages (pytest, httpx)"
fi
grep -qE '^-r requirements\.txt' "${UI_REQ_TEST}" \
  || fail "requirements-test.txt must include requirements.txt (-r requirements.txt)"
ok "UI requirements: runtime file fully pinned, test file extends it"

# The config is written only when absent: the install must be guarded by a
# file-existence test on ${UI_CONF}, and never written unconditionally.
UI_CONF=/etc/tankie/ui.yaml
# shellcheck disable=SC2016  # literal patterns: ${UI_CONF} is matched as text
grep -q 'if \[ ! -f "${UI_CONF}" \]' "${UI_SETUP}" \
  || fail "setup-ui.sh must install ${UI_CONF} only when it is absent"
# Exactly one statement writes the config, and it sits inside that guard.
writes="$(grep -cE '^[[:space:]]*install .*"\$\{UI_CONF\}"' "${UI_SETUP}" || true)"
[ "${writes}" -eq 1 ] || fail "setup-ui.sh must write ${UI_CONF} in exactly one guarded place (found ${writes})"
# shellcheck disable=SC2016
guard_line="$(grep -n 'if \[ ! -f "${UI_CONF}" \]' "${UI_SETUP}" | head -1 | cut -d: -f1)"
write_line="$(grep -nE '^[[:space:]]*install .*"\$\{UI_CONF\}"' "${UI_SETUP}" | head -1 | cut -d: -f1)"
[ "${write_line}" -gt "${guard_line}" ] || fail "setup-ui.sh writes ${UI_CONF} before the absent check"
ok "setup-ui.sh installs /etc/tankie/ui.yaml only when absent"

# No pip outside the UI venv: every pip call must go through ${UI_VENV}/bin/pip.
# Command position only: start of line, or after ; & | ( — so message text is ignored.
pip_calls="$(grep -nE '(^|[;&|(])[[:space:]]*(sudo[[:space:]]+)?pip3?[[:space:]]' "${UI_SETUP}" \
  | grep -vE '^[0-9]+:[[:space:]]*#' | grep -v 'bin/pip' || true)"
if [ -n "${pip_calls}" ]; then
  fail "setup-ui.sh calls pip outside the venv (PEP 668): ${pip_calls}"
fi
ok "setup-ui.sh uses pip only inside the venv"

# --- 8. serial bridge systemd watchdog (issue #194) ---------------------------
# bridge.py sends READY=1 / WATCHDOG=1 / STOPPING=1 over NOTIFY_SOCKET, so the
# unit must be Type=notify, with a watchdog that systemd enforces and restarts.
grep -qx 'Type=notify' "${UNIT}" \
  || fail "tankie-serial.service must be Type=notify (bridge.py sends READY=1)"
grep -qx 'NotifyAccess=main' "${UNIT}" \
  || fail "tankie-serial.service must set NotifyAccess=main"
grep -qE '^WatchdogSec=[1-9][0-9]*$' "${UNIT}" \
  || fail "tankie-serial.service must set WatchdogSec=<seconds> (bridge pings at half of it)"
grep -qx 'Restart=always' "${UNIT}" \
  || fail "tankie-serial.service must keep Restart=always (a watchdog restart must happen)"
grep -qE '^TimeoutStartSec=[1-9][0-9]*$' "${UNIT}" \
  || fail "tankie-serial.service must bound start-up with TimeoutStartSec=<seconds>"
if grep -qE '^ExecStart=.*--daemon' "${UNIT}"; then
  fail "tankie-serial.service ExecStart must not use --daemon (a forking bridge breaks Type=notify)"
fi
ok "tankie-serial.service is Type=notify with WatchdogSec, TimeoutStartSec, NotifyAccess=main, Restart=always"

grep -q 'def sd_notify' "${BRIDGE_PY}" \
  || fail "bridge.py must define sd_notify (issue #194)"
grep -q 'sd_notify("READY=1")' "${BRIDGE_PY}" \
  || fail "bridge.py must send READY=1 from start()"
grep -q 'sd_notify("STOPPING=1")' "${BRIDGE_PY}" \
  || fail "bridge.py must send STOPPING=1 from stop()"
ok "bridge.py sends READY=1 and STOPPING=1 through sd_notify"

# --- 10. config-tab permissions (#199, follow-up #219) ----------------------
# The UI (user pi) saves brain.yaml, serial_bridge.yaml and ui.yaml. /etc/tankie
# is root:pi 1775 (sticky) so only the owner of a file can replace it. Root-only
# files there (mediamtx.yml, flash.env, backups) must never go to pi.
INSTALLERS=(raspberry_pi/brain/setup-brain.sh raspberry_pi/serial_bridge/setup-serial.sh raspberry_pi/ui/setup-ui.sh)
extract_helper() { sed -n '/^share_config_with_ui() {/,/^}/p' "$1"; }
ref_helper="$(extract_helper "${INSTALLERS[0]}")"
[ -n "${ref_helper}" ] || fail "setup-brain.sh must define share_config_with_ui"
for f in "${INSTALLERS[@]}"; do
  [ "$(extract_helper "$f")" = "${ref_helper}" ] \
    || fail "$f: share_config_with_ui differs from setup-brain.sh (keep the three copies identical)"
done
ok "share_config_with_ui is defined identically in the three installers"

grep -qF 'chmod 1775 "${dir}"' <<<"${ref_helper}" \
  || fail "share_config_with_ui must make /etc/tankie sticky (chmod 1775)"
grep -qF 'chown "${RUN_USER}:${RUN_USER}" "${file}"' <<<"${ref_helper}" \
  || fail "share_config_with_ui must hand each editable file to RUN_USER"
ok "share_config_with_ui sets the sticky dir 1775 and gives files to RUN_USER"

grep -qE '^share_config_with_ui 0644 "\$\{BRAIN_CONF\}" \|\| exit 1$' raspberry_pi/brain/setup-brain.sh \
  || fail "setup-brain.sh must call: share_config_with_ui 0644 \"\${BRAIN_CONF}\" || exit 1"
grep -qE '^share_config_with_ui 0644 "\$\{SER_CONF\}" \|\| exit 1$' raspberry_pi/serial_bridge/setup-serial.sh \
  || fail "setup-serial.sh must call: share_config_with_ui 0644 \"\${SER_CONF}\" || exit 1"
grep -qE '^share_config_with_ui 0600 "\$\{UI_CONF\}" \|\| exit 1$' raspberry_pi/ui/setup-ui.sh \
  || fail "setup-ui.sh must call: share_config_with_ui 0600 \"\${UI_CONF}\" || exit 1"
ok "each installer hands its editable file to the UI user (brain/bridge 0644, ui 0600)"

if grep -nE 'share_config_with_ui' "${INSTALLERS[@]}" "${setup_sh}" | grep -E 'mediamtx|flash\.env|ESP_ENV'; then
  fail "a root-only file in /etc/tankie is handed to the UI user (see above)"
fi
# chown root:root (flash.env, issue #199 part 2) keeps a file root's; only a hand-over is refused.
if grep -nE 'chown|chgrp' "${setup_sh}" "${INSTALLERS[@]}" | grep -E 'ESP_ENV|mediamtx|flash\.env|\$\{CONF\}' | grep -vE 'chown root:root'; then
  fail "an installer changes the owner of a root-only /etc/tankie file (see above)"
fi
grep -qE '^chown "\$\{TANKIE_SER_RUN_USER\}:\$\{TANKIE_SER_RUN_USER\}" "\$\{TANKIE_SER_CONF\}"' "${setup_sh}" \
  || fail "setup.sh --reset-config path must give serial_bridge.yaml to the bridge user"
ok "root-only files (mediamtx.yml, flash.env) are never handed to pi"

grep -qF 'install -m 0600 -o "${RUN_USER}" -g "${RUN_USER}"' raspberry_pi/ui/setup-ui.sh \
  || fail "setup-ui.sh must install ui.yaml owned by RUN_USER with mode 0600"
grep -qE 'getent group "\$\{RUN_USER\}".*die' raspberry_pi/ui/setup-ui.sh \
  || fail "setup-ui.sh must stop with an error when the RUN_USER group is missing"
ok "setup-ui.sh installs ui.yaml 0600 owned by pi and stops when the pi group is missing"

# Run the real helper as the current user (what the brain dry run does): it must
# set the dir sticky 1775, hand the file over and keep its mode; a second run is a no-op.
tmpd="$(mktemp -d "${TMPDIR:-/tmp}/tankie-perm.XXXXXX")"
mkdir "${tmpd}/etc"
printf 'reflex_hz: 10\n' > "${tmpd}/etc/brain.yaml"
printf 'other: 1\n' > "${tmpd}/etc/mediamtx.yml"
chmod 0600 "${tmpd}/etc/brain.yaml"
(
  RUN_USER="$(id -un)"
  warn() { echo "warn: $*" >&2; }
  eval "${ref_helper}"
  share_config_with_ui 0644 "${tmpd}/etc/brain.yaml" || exit 1
  share_config_with_ui 0644 "${tmpd}/etc/brain.yaml" || exit 1
) || { rm -rf "${tmpd}"; fail "share_config_with_ui failed when run as $(id -un)"; }
[ "$(stat -c '%a' "${tmpd}/etc")" = "1775" ] || { rm -rf "${tmpd}"; fail "/etc/tankie must be mode 1775 after the helper"; }
[ "$(stat -c '%a' "${tmpd}/etc/brain.yaml")" = "644" ] || { rm -rf "${tmpd}"; fail "brain.yaml must be mode 0644"; }
[ "$(stat -c '%U' "${tmpd}/etc/brain.yaml")" = "$(id -un)" ] || { rm -rf "${tmpd}"; fail "brain.yaml must be owned by RUN_USER"; }
rm -rf "${tmpd}"
ok "the helper sets 1775 on the dir and 0644 pi-owned on the file (idempotent, as $(id -un))"

# --- 11. root-run writes into /etc/tankie (#199 follow-up) -------------------
# pi can create new names in /etc/tankie (the dir is sticky, not closed). Anything
# root writes or reads there by a predictable name can be planted: backups and
# flash.env must never follow such a name.
BACKUP_WRITERS=(raspberry_pi/setup.sh raspberry_pi/serial_bridge/setup-serial.sh raspberry_pi/brain/setup-brain.sh)
for f in "${BACKUP_WRITERS[@]}"; do
  if grep -nE 'BACKUP=.*date' "$f"; then
    fail "$f: backup name is predictable (date); use mktemp (see above)"
  fi
  if grep -nE '^[[:space:]]*cp ' "$f" | grep -i 'backup' | grep -v 'remove-destination'; then
    fail "$f: plain cp into a backup name; use cp -P --remove-destination after mktemp"
  fi
  # Only files that actually write a backup (assign BACKUP=) must use the safe
  # pattern; setup.sh no longer writes one (it delegates to setup-serial.sh, #176).
  if grep -qE 'BACKUP=' "$f"; then
    grep -qE 'BACKUP="\$\(mktemp "\$\{[A-Z_]+\}\.bak\.XXXXXX"\)"' "$f" \
      || fail "$f: the backup name must come from mktemp (root creates it, O_EXCL)"
    grep -qF 'cp -P --remove-destination -- "${' "$f" \
      || fail "$f: backup copy must be cp -P --remove-destination (never follow a link)"
  fi
done
ok "backups in setup.sh, setup-serial.sh and setup-brain.sh are made with mktemp and cp -P"

if grep -nE 'cp .*BACKUP|cat .*BACKUP' raspberry_pi/ui/setup-ui.sh >/dev/null; then
  fail "setup-ui.sh must not back up into /etc/tankie by a predictable name"
fi

# flash.env: refuse a symlink, and write it through a root temp file + mv.
grep -qF 'if [ -L "${ESP_ENV}" ]; then' "${setup_sh}" \
  || fail "setup.sh must check flash.env for a symlink before writing it"
grep -qF 'ESP_ENV_TMP="$(mktemp "${ESP_ENV}.XXXXXX")"' "${setup_sh}" \
  || fail "setup.sh must write flash.env through a mktemp file"
grep -qF 'mv -f -- "${ESP_ENV_TMP}" "${ESP_ENV}"' "${setup_sh}" \
  || fail "setup.sh must rename the flash.env temp file into place"
if grep -qE 'cat > "\$\{ESP_ENV\}"' "${setup_sh}"; then
  fail "setup.sh must not write flash.env by name (cat > through a planted link)"
fi
link_line="$(grep -nF 'if [ -L "${ESP_ENV}" ]; then' "${setup_sh}" | head -1 | cut -d: -f1)"
write_line="$(grep -nF 'mv -f -- "${ESP_ENV_TMP}"' "${setup_sh}" | head -1 | cut -d: -f1)"
[ "${link_line}" -lt "${write_line}" ] || fail "setup.sh must refuse a symlinked flash.env before writing it"
ok "setup.sh refuses a symlinked flash.env and writes it through a root temp file"

# flash.env holds OTA_PASS (issue #199, part 2): root:root 0600, new and existing.
grep -qF 'chmod 0600 "${ESP_ENV_TMP}"' "${setup_sh}" \
  || fail "setup.sh must write flash.env as 0600 (OTA_PASS may be in it)"
if grep -qE 'chmod 0644 "\$\{ESP_ENV' "${setup_sh}"; then
  fail "setup.sh must not write flash.env as 0644"
fi
grep -qF 'chown root:root "${ESP_ENV_TMP}"' "${setup_sh}" \
  || fail "setup.sh must give the new flash.env temp file to root:root"
grep -qF 'chown root:root "${ESP_ENV}"' "${setup_sh}" && grep -qF 'chmod 0600 "${ESP_ENV}"' "${setup_sh}" \
  || fail "setup.sh must fix the owner and mode of an existing flash.env on every run"
ok "setup.sh writes flash.env root:root 0600 and fixes an existing one"

# flash.env is sourced by four scripts: each uses the same guard function.
GUARD_SCRIPTS=(raspberry_pi/build.sh raspberry_pi/flash_serial.sh raspberry_pi/flash_ota.sh tests/manual/flash_ota_test.sh)
extract_guard() { sed -n '/^load_system_flash_env() {/,/^}/p' "$1"; }
ref_guard="$(extract_guard "${GUARD_SCRIPTS[0]}")"
[ -n "${ref_guard}" ] || fail "build.sh must define load_system_flash_env"
for f in "${GUARD_SCRIPTS[@]}"; do
  [ "$(extract_guard "$f")" = "${ref_guard}" ] \
    || fail "$f: load_system_flash_env differs from build.sh (keep the copies identical)"
  if grep -nE '^[[:space:]]*\. /etc/tankie/flash\.env' "$f"; then
    fail "$f sources /etc/tankie/flash.env directly; use load_system_flash_env"
  fi
  grep -qx 'load_system_flash_env' "$f" || fail "$f must call load_system_flash_env"
done
grep -qF 'stat -c %u' <<<"${ref_guard}" && grep -qF '[ "${owner}" != 0 ]' <<<"${ref_guard}" \
  || fail "load_system_flash_env must require an owner of root"
grep -qF '8#022' <<<"${ref_guard}" || fail "load_system_flash_env must refuse group/world-writable files"
grep -qF '[ -L "${f}" ]' <<<"${ref_guard}" || fail "load_system_flash_env must refuse symlinks"
ok "build.sh, flash_serial.sh, flash_ota.sh and the manual test source flash.env only through the owner check"

# Runtime: the guard, extracted from build.sh, run on planted files. Not root here,
# so a root-owned file cannot be made in this test: the owner case covers "not root".
gdir="$(mktemp -d "${TMPDIR:-/tmp}/tankie-guard.XXXXXX")"
printf 'TANKIE_GUARD_MARK=planted\n' > "${gdir}/payload"
ln -s "${gdir}/payload" "${gdir}/link.env"
printf 'TANKIE_GUARD_MARK=user\n' > "${gdir}/user.env"
chmod 0644 "${gdir}/user.env"
guard_mark() {   # <path> -> prints the marker if the file was sourced, else nothing
  (
    unset TANKIE_GUARD_MARK
    eval "${ref_guard}"
    load_system_flash_env "$1" 2>/dev/null
    printf '%s' "${TANKIE_GUARD_MARK:-}"
  )
}
if [ -n "$(guard_mark "${gdir}/link.env")" ]; then rm -rf "${gdir}"; fail "a symlinked flash.env was sourced"; fi
if [ -n "$(guard_mark "${gdir}/missing.env")" ]; then rm -rf "${gdir}"; fail "a missing flash.env sourced something"; fi
if [ "$(id -u)" -ne 0 ]; then
  if [ -n "$(guard_mark "${gdir}/user.env")" ]; then rm -rf "${gdir}"; fail "a flash.env not owned by root was sourced"; fi
  ok "load_system_flash_env ignores a symlink and a file not owned by root (as $(id -un))"
  # A 0600 root file is unreadable to a non-root run: the guard warns and skips it.
  printf 'TANKIE_GUARD_MARK=secret\n' > "${gdir}/private.env"
  chmod 0000 "${gdir}/private.env"
  if [ -n "$(guard_mark "${gdir}/private.env")" ]; then rm -rf "${gdir}"; fail "an unreadable flash.env was sourced"; fi
  unread_msg="$( (unset TANKIE_GUARD_MARK; eval "${ref_guard}"; load_system_flash_env "${gdir}/private.env") 2>&1 )"
  case "${unread_msg}" in
    *"cannot read it"*) ;;
    *) rm -rf "${gdir}"; fail "an unreadable flash.env must print a warning (got: ${unread_msg})" ;;
  esac
  ok "load_system_flash_env skips an unreadable flash.env with a warning (as $(id -un))"
else
  ok "load_system_flash_env ignores a symlink (root run: the not-root-owned case is skipped)"
fi
rm -rf "${gdir}"

# --- 12. installed flash helpers (setup.sh copies them to /usr/local/bin) ----
# The installed copies have no conf/ or build.sh beside them, so they must find
# flash.conf in /etc/tankie (or $TANKIE_FLASH_CONF) and build.sh on PATH.
grep -qF 'ESP_CONF="/etc/tankie/flash.conf"' "${setup_sh}" \
  || fail "setup.sh must install flash.conf to /etc/tankie/flash.conf"
grep -qF 'install -m 0644 "${SRC_ESP_CONF}" "${ESP_CONF}"' "${setup_sh}" \
  || fail "setup.sh must install conf/flash.conf to /etc/tankie/flash.conf (mode 0644)"
grep -qF 'ESP_CONF_BAK="$(mktemp "${ESP_CONF}.bak.XXXXXX")"' "${setup_sh}" \
  || fail "setup.sh --reset-config must back up flash.conf through mktemp"
for f in raspberry_pi/flash_ota.sh raspberry_pi/flash_serial.sh tests/manual/flash_ota_test.sh; do
  grep -qF 'SYSTEM_FLASH_CONF=/etc/tankie/flash.conf' "$f" || fail "$f must fall back to /etc/tankie/flash.conf"
  grep -qF 'TANKIE_FLASH_CONF' "$f" || fail "$f must accept TANKIE_FLASH_CONF"
done
for f in raspberry_pi/flash_ota.sh raspberry_pi/flash_serial.sh; do
  grep -qF 'command -v tankie-build' "$f" || fail "$f must find build.sh as tankie-build on PATH when installed"
done
# issue #201 follow-up: the ESP refuses Basic auth, so the OTA scripts send Digest
# credentials through a curl config file (-K), never an Authorization: Basic header.
for f in raspberry_pi/flash_ota.sh tests/manual/flash_ota_test.sh; do
  grep -qE 'Authorization: Basic|base64 -w0|-H "@' "$f" \
    && fail "$f must not send Basic auth (the ESP refuses it): use digest + curl -K"
  grep -qF 'digest\n' "$f" || fail "$f must write 'digest' to the curl config file"
done
ok "the OTA scripts send Digest auth through a curl config file, not Basic"
grep -qF 'command -v tankie-flash-ota' tests/manual/flash_ota_test.sh \
  || fail "flash_ota_test.sh must find flash_ota.sh as tankie-flash-ota on PATH when installed"
ok "installed flash helpers: flash.conf and build.sh lookups, setup.sh installs /etc/tankie/flash.conf"

# The flash.conf lookup block (flash_conf_is_safe + lookup) must be the same code in
# all three scripts, like load_system_flash_env above.
FLASH_BLOCK_SCRIPTS=(raspberry_pi/flash_ota.sh raspberry_pi/flash_serial.sh tests/manual/flash_ota_test.sh)
extract_flash_block() { sed -n '/^# BEGIN flash.conf lookup/,/^# END flash.conf lookup/p' "$1"; }
ref_block="$(extract_flash_block "${FLASH_BLOCK_SCRIPTS[0]}")"
[ -n "${ref_block}" ] || fail "${FLASH_BLOCK_SCRIPTS[0]} must contain the flash.conf lookup block"
for f in "${FLASH_BLOCK_SCRIPTS[@]}"; do
  [ "$(extract_flash_block "$f")" = "${ref_block}" ] \
    || fail "$f: the flash.conf lookup block differs from flash_ota.sh (keep the copies identical)"
  grep -qx 'SYSTEM_FLASH_CONF=/etc/tankie/flash.conf' "$f" || fail "$f: the lookup block must set SYSTEM_FLASH_CONF"
  grep -qx 'FLASH_DIR="${SCRIPT_DIR}"   # the directory whose conf/ holds flash.conf' "$f" \
    || grep -qx 'FLASH_DIR="${REPO_ROOT}/raspberry_pi"' "$f" \
    || fail "$f must set FLASH_DIR (the directory whose conf/ holds flash.conf) before the block"
done
ok "the flash.conf lookup block is identical in flash_ota.sh, flash_serial.sh and flash_ota_test.sh"

# Runtime: flash_conf_is_safe on temp files. The owner check uses the current uid
# (root-owned files cannot be made here); the default expected owner is root.
gtmp="$(mktemp -d "${TMPDIR:-/tmp}/tankie-flash-guard2.XXXXXX")"
trap 'rm -rf "${gtmp}"' EXIT
eval "$(sed -n '/^flash_conf_is_safe() {/,/^}/p' raspberry_pi/flash_ota.sh)"
uid="$(id -u)"
printf 'OTA_USER=Tankie\n' > "${gtmp}/ok.conf"; chmod 0644 "${gtmp}/ok.conf"
printf 'OTA_USER=Tankie\n' > "${gtmp}/private.conf"; chmod 0600 "${gtmp}/private.conf"
printf 'OTA_USER=Tankie\n' > "${gtmp}/groupw.conf"; chmod 0664 "${gtmp}/groupw.conf"
printf 'OTA_USER=Tankie\n' > "${gtmp}/worldw.conf"; chmod 0646 "${gtmp}/worldw.conf"
ln -s "${gtmp}/ok.conf" "${gtmp}/link.conf"
mkdir "${gtmp}/dir"
expect_safe() {   # <label> <want: safe|unsafe> <args...>
  local label="$1" want="$2"; shift 2
  local got=unsafe
  if flash_conf_is_safe "$@"; then got=safe; fi
  [ "${got}" = "${want}" ] || fail "flash_conf_is_safe ${label}: expected ${want}, got ${got}"
}
expect_safe "regular 0644 owned by this uid" safe "${gtmp}/ok.conf" "${uid}"
expect_safe "regular 0600 (admin mode is kept)" safe "${gtmp}/private.conf" "${uid}"
expect_safe "symlink to a good file" unsafe "${gtmp}/link.conf" "${uid}"
expect_safe "group-writable 0664" unsafe "${gtmp}/groupw.conf" "${uid}"
expect_safe "world-writable 0646" unsafe "${gtmp}/worldw.conf" "${uid}"
expect_safe "a directory" unsafe "${gtmp}/dir" "${uid}"
expect_safe "missing file" unsafe "${gtmp}/missing.conf" "${uid}"
expect_safe "owner is not the expected uid" unsafe "${gtmp}/ok.conf" "$((uid + 1))"
if [ "${uid}" -eq 0 ]; then
  expect_safe "default owner (root), this run is root" safe "${gtmp}/ok.conf"
else
  expect_safe "default owner (root), this run is not root" unsafe "${gtmp}/ok.conf"
fi
ok "flash_conf_is_safe accepts a regular file of the expected owner and rejects symlinks, group/world-writable files, directories and wrong owners"

# Runtime: the lookup block itself, with only the /etc path replaced by a temp path.
lookup_block="$(extract_flash_block raspberry_pi/flash_ota.sh)"
mkdir -p "${gtmp}/checkout/conf" "${gtmp}/empty"
printf 'OTA_USER=Tankie\n' > "${gtmp}/checkout/conf/flash.conf"
printf 'OTA_USER=Tankie\n' > "${gtmp}/env.conf"
# run_lookup <system path> <FLASH_DIR> [TANKIE_FLASH_CONF]: prints FLASH_CONF, or the die message (rc 4)
run_lookup() {
  local sys="$1" fdir="$2" env_conf="${3:-}"
  (
    die() { printf '%s\n' "$*" >&2; exit 4; }
    unset TANKIE_FLASH_CONF
    if [ -n "${env_conf}" ]; then TANKIE_FLASH_CONF="${env_conf}"; export TANKIE_FLASH_CONF; fi
    FLASH_DIR="${fdir}"
    eval "$(printf '%s\n' "${lookup_block}" | sed "s|^SYSTEM_FLASH_CONF=/etc/tankie/flash.conf|SYSTEM_FLASH_CONF=${sys}|")"
    printf 'FLASH_CONF=%s\n' "${FLASH_CONF}"
  ) 2>&1
}
run_rc() {   # same, prints the exit status on the last line
  local out rc=0
  out="$(run_lookup "$@")" || rc=$?
  printf '%s\nRC=%s\n' "${out}" "${rc}"
}
out="$(run_rc "${gtmp}/absent.conf" "${gtmp}/empty")"
case "${out}" in *"flash.conf not found (tried"*"absent.conf"*"RC=4"*) ;; *) fail "lookup with no conf must list the paths tried (got: ${out})" ;; esac
out="$(run_rc "${gtmp}/absent.conf" "${gtmp}/checkout")"
case "${out}" in *"FLASH_CONF=${gtmp}/checkout/conf/flash.conf"*) ;; *) fail "lookup must prefer conf/flash.conf beside the script (got: ${out})" ;; esac
out="$(run_rc "${gtmp}/absent.conf" "${gtmp}/checkout" "${gtmp}/env.conf")"
case "${out}" in *"FLASH_CONF=${gtmp}/env.conf"*) ;; *) fail "TANKIE_FLASH_CONF must win over the checkout (got: ${out})" ;; esac
out="$(run_rc "${gtmp}/private.conf" "${gtmp}/empty")"
if [ "${uid}" -eq 0 ]; then
  case "${out}" in *"FLASH_CONF=${gtmp}/private.conf"*) ;; *) fail "a root-owned 0600 /etc flash.conf must be accepted (got: ${out})" ;; esac
else
  case "${out}" in *"sourced as root"*"RC=4"*) ;; *) fail "a 0600 /etc flash.conf not owned by root must be refused (got: ${out})" ;; esac
fi
out="$(run_rc "${gtmp}/groupw.conf" "${gtmp}/empty")"
case "${out}" in *"sourced as root"*"RC=4"*) ;; *) fail "a group-writable /etc flash.conf must be refused (got: ${out})" ;; esac
out="$(run_rc "${gtmp}/link.conf" "${gtmp}/empty")"
case "${out}" in *"sourced as root"*"RC=4"*) ;; *) fail "a symlinked /etc flash.conf must be refused (got: ${out})" ;; esac
out="$(run_rc "${gtmp}/ok.conf" "${gtmp}/empty")"
if [ "${uid}" -eq 0 ]; then
  case "${out}" in *"FLASH_CONF=${gtmp}/ok.conf"*) ;; *) fail "a root-owned 0644 /etc flash.conf must be accepted (got: ${out})" ;; esac
else
  case "${out}" in *"sourced as root"*"RC=4"*) ;; *) fail "a /etc flash.conf not owned by root must be refused (got: ${out})" ;; esac
fi
ok "the flash.conf lookup: TANKIE_FLASH_CONF, then the checkout, then /etc (with symlink, mode and owner refusals)"
trap - EXIT
rm -rf "${gtmp}"

# Runtime: copies in a temp tree that mimics /usr/local/bin. A clean environment
# (only PATH, HOME and the test's variables), a shim dir first on PATH with fake
# arduino-cli and tankie-build, and no network: each run stops at a fake step.
if [ -e /etc/tankie/flash.env ]; then
  ok "installed-copy runs skipped: /etc/tankie/flash.env exists here and would override the test's variables"
else
  flash_tmp="$(mktemp -d "${TMPDIR:-/tmp}/tankie-flash-install.XXXXXX")"
  trap 'rm -rf "${flash_tmp}"' EXIT
  mkdir -p "${flash_tmp}/usr/local/bin" "${flash_tmp}/shim" "${flash_tmp}/home" \
    "${flash_tmp}/sketch" "${flash_tmp}/out" \
    "${flash_tmp}/home/.arduino15/packages/esp8266/hardware/esp8266/1.0.0/tools/esptool"
  # The scripts run `ls` over *.ino, *.h, *.cpp and data/*; every glob needs a match,
  # or ls fails and set -o pipefail stops the script silently.
  mkdir -p "${flash_tmp}/sketch/data"
  : > "${flash_tmp}/sketch/tankie.ino"
  : > "${flash_tmp}/sketch/tankie.h"
  : > "${flash_tmp}/sketch/tankie.cpp"
  : > "${flash_tmp}/sketch/data/index.html"
  : > "${flash_tmp}/home/.arduino15/packages/esp8266/hardware/esp8266/1.0.0/tools/esptool/esptool.py"
  cp raspberry_pi/conf/flash.conf "${flash_tmp}/flash.conf"
  cp raspberry_pi/flash_ota.sh "${flash_tmp}/usr/local/bin/tankie-flash-ota"
  cp raspberry_pi/flash_serial.sh "${flash_tmp}/usr/local/bin/tankie-flash"
  cp tests/manual/flash_ota_test.sh "${flash_tmp}/usr/local/bin/tankie-flash-ota-test"
  printf '#!/usr/bin/env bash\nexit 0\n' > "${flash_tmp}/shim/arduino-cli"
  printf '#!/usr/bin/env bash\necho FAKE-BUILD-RAN\nexit 3\n' > "${flash_tmp}/shim/tankie-build"
  printf '#!/usr/bin/env bash\nexit 0\n' > "${flash_tmp}/shim/tankie-flash-ota"
  chmod +x "${flash_tmp}"/shim/*

  # run_installed <script> <VAR=value>... : runs in a clean env, sets RUN_OUT and RUN_RC
  run_installed() {
    local script="$1"; shift
    RUN_RC=0
    RUN_OUT="$(env -i PATH="${flash_tmp}/shim:/usr/bin:/bin" HOME="${flash_tmp}/home" "$@" \
      bash "${script}" 2>&1)" || RUN_RC=$?
  }
  build_env=("TANKIE_SKETCH_DIR=${flash_tmp}/sketch" "TANKIE_FLASH_DIR=${flash_tmp}/out")

  # (a) flash_ota.sh copy: flash.conf comes from TANKIE_FLASH_CONF, and the build
  # step finds tankie-build on PATH. The fake build stops the run before any network.
  run_installed "${flash_tmp}/usr/local/bin/tankie-flash-ota" \
    "TANKIE_FLASH_CONF=${flash_tmp}/flash.conf" "${build_env[@]}"
  case "${RUN_OUT}" in *"flash.conf not found"*|*"build.sh not found"*)
    fail "installed flash_ota.sh did not find flash.conf or build.sh: ${RUN_OUT}" ;; esac
  case "${RUN_OUT}" in *FAKE-BUILD-RAN*) ;; *) fail "installed flash_ota.sh did not reach tankie-build on PATH: ${RUN_OUT}" ;; esac
  [ "${RUN_RC}" -ne 0 ] || fail "the fake build exits 3; installed flash_ota.sh must stop there"
  ok "installed flash_ota.sh finds flash.conf (TANKIE_FLASH_CONF) and tankie-build on PATH"

  # (b) flash_serial.sh copy: same lookups (its port and esptool are faked).
  run_installed "${flash_tmp}/usr/local/bin/tankie-flash" \
    "TANKIE_FLASH_CONF=${flash_tmp}/flash.conf" "FLASH_SERIAL_PORT=/dev/null" "${build_env[@]}"
  case "${RUN_OUT}" in *"flash.conf not found"*|*"build.sh not found"*)
    fail "installed flash_serial.sh did not find flash.conf or build.sh: ${RUN_OUT}" ;; esac
  case "${RUN_OUT}" in *FAKE-BUILD-RAN*) ;; *) fail "installed flash_serial.sh did not reach tankie-build on PATH: ${RUN_OUT}" ;; esac
  ok "installed flash_serial.sh finds flash.conf (TANKIE_FLASH_CONF) and tankie-build on PATH"

  # (c) no TANKIE_FLASH_CONF and no conf/ beside the copy: the error lists both places.
  if [ -e /etc/tankie/flash.conf ]; then
    ok "flash.conf not-found message check skipped: /etc/tankie/flash.conf exists here"
  else
    run_installed "${flash_tmp}/usr/local/bin/tankie-flash-ota" "${build_env[@]}"
    [ "${RUN_RC}" -ne 0 ] || fail "installed flash_ota.sh must fail without any flash.conf"
    case "${RUN_OUT}" in
      *"flash.conf not found (tried"*"/usr/local/bin/conf/flash.conf"*"/etc/tankie/flash.conf"*) ;;
      *) fail "missing flash.conf must list the paths tried (got: ${RUN_OUT})" ;;
    esac
    ok "installed flash_ota.sh reports the flash.conf paths it tried"
  fi

  # (d) flash_ota_test.sh copy (dry run, no network): flash_ota.sh is found as tankie-flash-ota.
  dry_rc=0
  dry_out="$(env -i PATH="${flash_tmp}/shim:/usr/bin:/bin" HOME="${flash_tmp}/home" \
    "TANKIE_FLASH_CONF=${flash_tmp}/flash.conf" \
    bash "${flash_tmp}/usr/local/bin/tankie-flash-ota-test" --dry-run 2>&1)" || dry_rc=$?
  [ "${dry_rc}" -eq 0 ] || fail "installed flash_ota_test.sh --dry-run must pass (rc ${dry_rc}): ${dry_out}"
  case "${dry_out}" in *"dry-run OK: OTA_URL="*) ;; *) fail "installed flash_ota_test.sh --dry-run printed no OK line: ${dry_out}" ;; esac
  ok "installed flash_ota_test.sh --dry-run finds flash.conf and tankie-flash-ota"

  trap - EXIT
  rm -rf "${flash_tmp}"
fi

echo "[pi_install_check] all checks passed (issues #53, #191, #194, #197, #199, #199 follow-up, #199 part 2)"

