#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Tankie — flash the ESP8266 (NodeMCU D1 Mini) firmware from the Pi Zero 2 W
#
# Chain:  D1 Mini --(CH340 1a86:7523)--> passive USB hub --> Pi OTG port
# The CH340 drives EN (RST) + IO0 (BOOT) from DTR/RTS, so esptool can force
# the chip into download mode automatically — no button dance needed.
#
# Steps:
#   1. Build the sketch via build.sh (arduino-cli, esp8266 core) unless a
#      fresh binaries already exist (rebuild only when the sources are newer).
#   2. Flash the merged image AND the LittleFS data partition with esptool
#      (both ship from the esp8266 core package).
#   3. Verify the chip rebooted and is running the new firmware by reading
#      its UART0 console (the firmware streams "Battery Voltage: …" lines).
#
# Usage:
#   bash flash_serial.sh                 # port defaults to /dev/ttyUSB0 (flash.conf)
#   FLASH_SERIAL_PORT=/dev/ttyUSB1 bash flash_serial.sh
#
# flash.conf is read from $TANKIE_FLASH_CONF if set, else conf/flash.conf next
# to this script (a checkout), else /etc/tankie/flash.conf (installed by setup.sh).
#
# Requirements (one-time, see raspberry_pi/README.md "Flashing the ESP8266"):
#   * arduino-cli with the esp8266 core:  arduino-cli core install esp8266:esp8266
#   * pyserial (boot check only):         pip3 install --user pyserial
#
# Tracked: https://github.com/a-i-a-d/Tankie/issues/21
# ---------------------------------------------------------------------------
set -euo pipefail

log()  { printf '\033[1;32m[flash]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[flash]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[flash]\033[0m %s\n' "$*" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# --- configuration ----------------------------------------------------------
# Defaults live in flash.conf (issue #44 D, shared with flash_ota.sh). A value
# already set in the environment wins over the flash.conf default, and the
# system-wide /etc/tankie/flash.env (written by setup.sh) wins over both.
FLASH_DIR="${SCRIPT_DIR}"   # the directory whose conf/ holds flash.conf
# BEGIN flash.conf lookup (identical in flash_ota.sh, flash_serial.sh, flash_ota_test.sh)
# flash.conf is looked up in this order: $TANKIE_FLASH_CONF, conf/flash.conf under
# FLASH_DIR (the checkout), /etc/tankie/flash.conf (installed by setup.sh).
# flash_conf_is_safe <path> [uid]: true only for a regular file, not a symlink, owned
# by uid (default 0, root) and not group- or world-writable. The /etc copy is sourced
# as root, so a non-root user must not be able to plant one there.
flash_conf_is_safe() {
  local f="$1" want="${2:-0}" mode
  if [ -L "${f}" ] || [ ! -f "${f}" ]; then
    return 1
  fi
  if [ "$(stat -c %u "${f}")" != "${want}" ]; then
    return 1
  fi
  mode="$(stat -c %a "${f}")"
  [ $(( 8#${mode} & 8#022 )) -eq 0 ]
}
SYSTEM_FLASH_CONF=/etc/tankie/flash.conf
if [ -n "${TANKIE_FLASH_CONF:-}" ]; then
  FLASH_CONF="${TANKIE_FLASH_CONF}"
elif [ -f "${FLASH_DIR}/conf/flash.conf" ]; then
  FLASH_CONF="${FLASH_DIR}/conf/flash.conf"
else
  FLASH_CONF="${SYSTEM_FLASH_CONF}"
fi
if [ ! -f "${FLASH_CONF}" ]; then
  FLASH_CONF_TRIED="${FLASH_DIR}/conf/flash.conf, ${SYSTEM_FLASH_CONF}"
  if [ -n "${TANKIE_FLASH_CONF:-}" ]; then
    FLASH_CONF_TRIED="TANKIE_FLASH_CONF=${TANKIE_FLASH_CONF}, ${FLASH_CONF_TRIED}"
  fi
  die "flash.conf not found (tried ${FLASH_CONF_TRIED}); run setup.sh or set TANKIE_FLASH_CONF"
fi
if [ "${FLASH_CONF}" = "${SYSTEM_FLASH_CONF}" ] && ! flash_conf_is_safe "${FLASH_CONF}"; then
  die "${FLASH_CONF} is sourced as root: it must be a root-owned regular file, not a symlink, not group- or world-writable"
fi
# END flash.conf lookup
# shellcheck disable=SC1091
. "${FLASH_CONF}"
# flash.env is sourced as shell code, so only root may be able to change it
# (#199 follow-up). A symlink, a non-regular file, a file not owned by root, or
# one that is group/world-writable is ignored with a warning. setup.sh writes it
# 0600 (issue #199 part 2: OTA_PASS may be in it), so a run as a non-root user
# cannot read it: that is a warning, and the file is skipped. Then OTA_USER and
# OTA_PASS come from conf/flash.conf or the environment. The same check is in
# every script that sources it (tests/pi_install_check.sh keeps them equal).
# shellcheck disable=SC2120  # the optional path is for the guard test
load_system_flash_env() {   # [path]
  local f="${1:-/etc/tankie/flash.env}" owner mode why=""
  [ -e "${f}" ] || [ -L "${f}" ] || return 0
  if [ -L "${f}" ] || [ ! -f "${f}" ]; then
    why="not a regular file"
  elif [ ! -r "${f}" ]; then
    printf 'warning: not reading %s: this user cannot read it (run with sudo, or set TANKIE_SKETCH_DIR, TANKIE_FLASH_DIR, OTA_USER and OTA_PASS in the environment or conf/flash.conf)\n' "${f}" >&2
    return 0
  else
    owner="$(stat -c %u "${f}" 2>/dev/null)" || owner=""
    mode="$(stat -c %a "${f}" 2>/dev/null)" || mode=""
    if [ "${owner}" != 0 ]; then
      why="not owned by root"
    elif [ -z "${mode}" ] || [ $(( 8#${mode} & 8#022 )) -ne 0 ]; then
      why="group- or world-writable"
    fi
  fi
  if [ -n "${why}" ]; then
    printf 'warning: ignoring %s: %s\n' "${f}" "${why}" >&2
    return 0
  fi
  # shellcheck disable=SC1090
  . "${f}"
}
load_system_flash_env

PORT="${FLASH_SERIAL_PORT}"
BAUD="${FLASH_SERIAL_BAUD}"

SKETCH_DIR="${TANKIE_SKETCH_DIR:-${REPO_ROOT}/tankie}"
OUT_DIR="${TANKIE_FLASH_DIR:-/tmp/tankie-flash}"   # stable dir -> shared with build.sh
BIN="${OUT_DIR}/tankie.ino.bin"
DATA_BIN="${OUT_DIR}/tankie.ino.data.bin"
# build.sh: next to this script (a checkout), else the installed tankie-build.
BUILD_SH="${SCRIPT_DIR}/build.sh"
if [ ! -f "${BUILD_SH}" ]; then
  BUILD_SH="$(command -v tankie-build 2>/dev/null || true)"
  [ -n "${BUILD_SH}" ] || BUILD_SH=/usr/local/bin/tankie-build
fi

# --- preflight ---------------------------------------------------------------
[ -f "${BUILD_SH}" ] || die "build.sh not found (tried ${SCRIPT_DIR}/build.sh, tankie-build in PATH, /usr/local/bin/tankie-build)"
[ -f "${SKETCH_DIR}/tankie.ino" ] || die "sketch not found: ${SKETCH_DIR}/tankie.ino"
command -v arduino-cli >/dev/null 2>&1 || die "arduino-cli not found in PATH"
[ -e "${PORT}" ] || die "serial port ${PORT} not present (is the CH340/D1 Mini connected?)"

# esptool ships inside the esp8266 core package
ESPTOOL="$(ls -d "${HOME}"/.arduino15/packages/esp8266/hardware/esp8266/*/tools/esptool/esptool.py 2>/dev/null | sort -V | tail -1 || true)"
[ -n "${ESPTOOL}" ] && [ -f "${ESPTOOL}" ] || die "esptool.py not found — run: arduino-cli core install esp8266:esp8266"

# --- 1. build (skip only if BOTH images exist and are newer than every source) --
# The flash needs the data partition too (#162): a fresh firmware alone is not
# enough to skip, or the flash dies later with "data partition missing".
LATEST_SOURCE="$(ls -t "${SKETCH_DIR}"/*.ino "${SKETCH_DIR}"/*.h "${SKETCH_DIR}"/*.cpp "${SKETCH_DIR}"/data/* 2>/dev/null | head -1)"
if [ -f "${BIN}" ] && [ -f "${DATA_BIN}" ] && [ -n "${LATEST_SOURCE}" ] \
   && [ ! "${LATEST_SOURCE}" -nt "${BIN}" ] && [ ! "${LATEST_SOURCE}" -nt "${DATA_BIN}" ]; then
  log "reusing existing build ${BIN} + ${DATA_BIN} (newer than sources)"
else
  bash "${BUILD_SH}"
  [ -f "${BIN}" ] || die "build did not produce ${BIN}"
fi
[ -f "${DATA_BIN}" ] || die "data partition ${DATA_BIN} missing — run build.sh (needs the esp8266 core's mklittlefs)"

# --- 2. flash ----------------------------------------------------------------
# Default esptool reset (DTR/RTS) puts the ESP8266 into download mode and
# hard-resets it afterwards — this is exactly what the CH340 wiring provides.
#
# NOTE (issue #54): only 0x0 (firmware) and 0x200000 (LittleFS data partition)
# are written. The WiFi config now lives in the reserved EEPROM flash sector
# 0x3FB000 (see tankie/wificfg.h), which is intentionally NOT erased here —
# so a serial re-flash keeps the saved network (and a failed/corrupt fs-OTA no
# longer strands the ESP on the config-portal AP).
log "flashing ${PORT} @ ${BAUD} baud …"
python3 "${ESPTOOL}" --chip esp8266 --port "${PORT}" --baud "${BAUD}" \
  write_flash 0x0 "${BIN}" 0x200000 "${DATA_BIN}"

# --- 3. boot verification ----------------------------------------------------
log "waiting for the ESP8266 to reboot and reading its console …"
if python3 - "${PORT}" <<'PY'
import sys, time
try:
    import serial
except ImportError:
    sys.exit(3)   # pyserial missing -> skip check, don't fail the flash
port = sys.argv[1]
# Issue #29: the firmware now runs at 921600 baud and emits a
# {"type":"hello",...} JSON line on boot. The old firmware
# (115200, "Battery Voltage" text) is still accepted as a fallback.
s = serial.Serial(port, 921600, timeout=1)
s.reset_input_buffer()
end = time.time() + 12
buf = b""
while time.time() < end:
    d = s.read(1024)
    if d:
        buf += d
        if b'"type":"hello"' in buf or b"Battery Voltage" in buf:
            break
s.close()
ok = (b'"type":"hello"' in buf) or (b"Battery Voltage" in buf)
sys.exit(0 if ok else 1)
PY
then
  log "OK: flash verified — new firmware is up (hello / console active)"
elif python3 -c "import serial" 2>/dev/null; then
  die "flash completed, but no firmware console output was seen — check the ESP power/UART"
else
  warn "flash completed (boot check skipped — pyserial not installed: pip3 install --user pyserial)"
fi
