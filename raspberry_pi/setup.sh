#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Tankie — Raspberry Pi Zero 2 W camera streaming setup (mediamtx)
#
# Sets up the video streaming stack from scratch on a fresh Raspberry Pi OS
# (64-bit) so that the IMX708 / Camera Module 3 (CSI port) is exposed as:
#
#   cam       : 1080p30 H.264  -> human (WebRTC :8889, HLS :8888, RTSP :8554, RTMP :1935)
#   cam_low   : 480p15  H.264  -> AI    (same protocols, path "cam_low")
#
# The camera + encoders only run while at least one client is connected
# (mediamtx `sourceOnDemand`), so there is zero bandwidth/CPU when idle.
#
# The mediamtx release binary is self-contained: it embeds the `mtxrpicam`
# camera helper, `libcamera`, and the Raspberry Pi IPA configs, so this
# script does NOT need to install GStreamer, ffmpeg, or libcamera from apt.
#
# It also installs the WiFi watchdog (wlan0-watchdog.sh + .timer + .service) that
# detects a missing wlan0 (brcmfmac firmware crash, see
# https://github.com/a-i-a-d/Tankie/issues/1) and reloads the driver /
# restarts NetworkManager to bring it back — no reboot needed.
#
# And it installs the ESP8266 (D1 Mini) toolchain (arduino-cli + the esp8266
# core, which ships the xtensa compiler, esptool, and mklittlefs), the external
# firmware libraries the sketch needs (ElegantOTA, ESPAsyncTCP, ESPAsyncWebServer,
# pinned, installed for root), plus the firmware helpers `tankie-build` and
# `tankie-flash` in /usr/local/bin, so a
# fresh system can build (firmware + LittleFS data partition) and flash the
# ESP from the Pi out of the box (see
# https://github.com/a-i-a-d/Tankie/issues/21).
#
# And (issue #53) it installs the Pi-side serial-bridge stack system-wide
# (daemon -> /usr/local/lib/tankie/bridge.py, CLI -> /usr/local/bin/tankie-serial,
# config -> /etc/tankie/serial_bridge.yaml, unit -> /etc/systemd/system) so the
# runtime never depends on where the repo checkout lives.
#
# And (issue #191) it installs the AI brain (python3 -m brain) as
# tankie-brain.service via brain/setup-brain.sh: package + venv under
# /usr/local/lib/tankie, config -> /etc/tankie/brain.yaml (kept if present).
#
# Usage:
#   sudo bash setup.sh
#   sudo bash setup.sh --reset-config   # also replaces /etc/tankie/serial_bridge.yaml,
#                                       # /etc/tankie/brain.yaml and /etc/tankie/flash.conf
#                                       # (each backed up to a mktemp name: <file>.bak.XXXXXX)
#
# The script is idempotent — safe to re-run to re-apply the configuration.
# ---------------------------------------------------------------------------
set -euo pipefail

# --- pinned, known-good versions -------------------------------------------
MEDIAMTX_VERSION="v1.21.1"
MEDIAMTX_ARCH="linux_arm64"
MEDIAMTX_URL="https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VERSION}/mediamtx_${MEDIAMTX_VERSION}_${MEDIAMTX_ARCH}.tar.gz"
# SHA256 of the official release tarball (pin for integrity)
MEDIAMTX_SHA256="6a3aa635fb60ea9b8d566ec306f0a42ff1b6b52a3942bc2baffbe55880d4c3dd"

# Pin the ElegantOTA firmware library (issue #44 D). flash_ota.sh drives the
# 4.x ElegantOTA HTTP API (/ota/metadata, /ota/start?mode=fr|fs&hash=,
# /ota/upload); ElegantOTA 3.x has no /ota/metadata and would die in the OTA
# preflight. Section 7 installs this version so a fresh setup builds a firmware
# the OTA flasher can talk to.
ELEGANTOTA_VERSION="4.0.0"
# The sketch also #includes ESPAsyncTCP.h and ESPAsyncWebServer.h, which are not
# in the esp8266 core. Pinned to the versions docs/build.md and tankie/sketch.yaml
# name. Section 7 installs them; build.sh fails without them.
ESPASYNCTCP_VERSION="1.2.4"
ESPASYNCWEBSERVER_VERSION="3.1.0"

# arduino-cli release pinned to the same version CI uses (.github/workflows/
# tests.yml, firmware-build). Installed from the release tarball, never from the
# repo's master install.sh (issue #162). One SHA256 per Linux build, taken from
# the official checksums file of the v1.5.1 release:
#   https://github.com/arduino/arduino-cli/releases/download/v1.5.1/1.5.1-checksums.txt
ARDUINO_CLI_VERSION="1.5.1"
ARDUINO_CLI_BIN="/usr/local/bin/arduino-cli"
ARDUINO_CLI_SHA256_ARMV7="890af36e9873606e4dfa743534846186621b9f3a339175ea3ec481adecf07143"
ARDUINO_CLI_SHA256_ARM64="1e69e077479f300614d4551334e0a33f08ee40b04315d83b8e7e0e94f0d0ee62"
ARDUINO_CLI_SHA256_X86_64="28a8e119c498a25607821c36cb2dc49e8463941b261a0d99091baa7bc692dd2b"

# --- system install locations (issue #53: everything location-independent) ---
# mediamtx lives in /usr/local (not /opt) and its config is in /etc/tankie,
# matching the serial-bridge layout below. All under /etc/tankie so the Pi
# config has one home (issue #48).
INSTALL_DIR="/usr/local/mediamtx"
BIN="${INSTALL_DIR}/mediamtx"
CONF="/etc/tankie/mediamtx.yml"
SERVICE="mediamtx.service"
WATCHDOG_SERVICE="wlan0-watchdog.service"
WATCHDOG_SCRIPT="/usr/local/bin/wlan0-watchdog.sh"
WATCHDOG_TIMER="wlan0-watchdog.timer"
ESP_BUILD_SCRIPT="/usr/local/bin/tankie-build"
ESP_FLASH_SCRIPT="/usr/local/bin/tankie-flash"
ESP_FLASH_OTA_SCRIPT="/usr/local/bin/tankie-flash-ota"
ESP_FLASH_OTA_TEST_SCRIPT="/usr/local/bin/tankie-flash-ota-test"
ESP_ENV="/etc/tankie/flash.env"
ESP_CONF="/etc/tankie/flash.conf"

# Serial-bridge install locations (issue #53).
TANKIE_SER_DIR="/usr/local/lib/tankie"
TANKIE_SER_CLI="/usr/local/bin/tankie-serial"
TANKIE_SER_CONF="/etc/tankie/serial_bridge.yaml"
TANKIE_SER_UNIT="/etc/systemd/system/tankie-serial.service"
TANKIE_SER_RUN_USER="${TANKIE_USER:-pi}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_CONF="${SCRIPT_DIR}/conf/mediamtx.yml"
SRC_SERVICE="${SCRIPT_DIR}/mediamtx.service"
SRC_WATCHDOG="${SCRIPT_DIR}/wlan0-watchdog.service"
SRC_WATCHDOG_SCRIPT="${SCRIPT_DIR}/wlan0-watchdog.sh"
SRC_TIMER="${SCRIPT_DIR}/wlan0-watchdog.timer"
SRC_ESP_BUILD="${SCRIPT_DIR}/build.sh"
SRC_ESP_FLASH="${SCRIPT_DIR}/flash_serial.sh"
SRC_ESP_FLASH_OTA="${SCRIPT_DIR}/flash_ota.sh"
SRC_ESP_FLASH_OTA_TEST="${SCRIPT_DIR}/../tests/manual/flash_ota_test.sh"
SRC_ESP_CONF="${SCRIPT_DIR}/conf/flash.conf"
SRC_SERIAL_YAML="${SCRIPT_DIR}/conf/serial_bridge.yaml"
SER_SETUP="${SCRIPT_DIR}/serial_bridge/setup-serial.sh"

# Brain install locations (issue #191): package + venv under /usr/local/lib/tankie
# (shared with the serial bridge), config in /etc/tankie/brain.yaml.
TANKIE_BRAIN_UNIT="/etc/systemd/system/tankie-brain.service"
BRAIN_SETUP="${SCRIPT_DIR}/brain/setup-brain.sh"
UI_CLI="/usr/local/bin/tankie-ui"
UI_CONF="/etc/tankie/ui.yaml"
TANKIE_UI_UNIT="/etc/systemd/system/tankie-ui.service"

# Forward --reset-config (if the caller passed it) into the serial-bridge and
# brain installs. The brain config is backed up only by setup-brain.sh; the
# serial config is handled by setup-serial.sh and section 8c (see #176).
SER_SETUP_ARGS=()
BRAIN_SETUP_ARGS=()
RESET_CONFIG=0
for arg in "$@"; do
  case "${arg}" in
    --reset-config) SER_SETUP_ARGS+=("--reset-config"); BRAIN_SETUP_ARGS+=("--reset-config"); RESET_CONFIG=1 ;;
    *) : ;;
  esac
done

# The sub-installers print their own "Useful commands" lines unless this is set;
# setup.sh prints one sorted summary at the end instead (see print_summary).
export TANKIE_SETUP_SUMMARY=deferred

# Log prefix scheme (one script -> one prefix, so every helper line can be
# grep'ed by colour/word without knowing which script emitted it):
#   log -> [setup] green/stdout
#   warn-> [setup] yellow/stderr
#   die -> [error] red/stderr
# warn uses [setup] to match setup-serial.sh (which setup.sh now invokes);
# die writes to stderr, like every other helper script in the repo.
log()  { printf '\033[1;32m[setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[setup]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

# Temp dirs created below are removed by this single EXIT trap. Blocks only
# assign their variable (TMP, ACLI_TMP); add new ones here rather than setting
# another `trap ... EXIT`, which would replace this one.
TMP=""
ACLI_TMP=""
cleanup() { rm -rf "${TMP:-}" "${ACLI_TMP:-}"; }
trap cleanup EXIT

# --- 0. sanity checks -------------------------------------------------------
[ "$(id -u)" -eq 0 ] || die "Please run as root (sudo bash setup.sh)"

ARCH="$(uname -m)"
if [ "${ARCH}" != "aarch64" ] && [ "${ARCH}" != "arm64" ]; then
  warn "Expected an arm64 (aarch64) Raspberry Pi, detected '${ARCH}'. Continuing, but the pinned binary is arm64."
fi

command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 \
  || die "curl or wget is required to download mediamtx"

# --- 1. enable the CSI camera interface (best-effort, idempotent) ----------
if command -v raspi-config >/dev/null 2>&1; then
  log "Enabling the camera interface (raspi-config)..."
  raspi-config nonint do_camera >/dev/null 2>&1 || warn "raspi-config do_camera failed (camera may already be enabled)"
fi

# Ensure the camera is auto-detected on the next boot (newer OS uses /boot/firmware)
for CFG in /boot/firmware/config.txt /boot/config.txt; do
  if [ -f "${CFG}" ]; then
    if ! grep -qE '^\s*camera_auto_detect=1' "${CFG}"; then
      log "Setting camera_auto_detect=1 in ${CFG}"
      echo "camera_auto_detect=1" | tee -a "${CFG}" >/dev/null
      REBOOT_NEEDED=1
    fi
    break
  fi
done

# --- 2. (service runs as root, matching the current as-built state) --------

# --- 3. install the mediamtx binary (skip if already the right version) ----
mkdir -p "${INSTALL_DIR}"

need_download=1
if [ -x "${BIN}" ]; then
  if "${BIN}" --version 2>/dev/null | grep -q "${MEDIAMTX_VERSION#v}"; then
    log "mediamtx ${MEDIAMTX_VERSION} already installed at ${BIN} — skipping download"
    need_download=0
  fi
fi

if [ "${need_download}" -eq 1 ]; then
  log "Downloading mediamtx ${MEDIAMTX_VERSION} (${MEDIAMTX_ARCH})..."
  TMP="$(mktemp -d)"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -o "${TMP}/mediamtx.tar.gz" "${MEDIAMTX_URL}"
  else
    wget -q -O "${TMP}/mediamtx.tar.gz" "${MEDIAMTX_URL}"
  fi

  if [ -n "${MEDIAMTX_SHA256}" ]; then
    log "Verifying SHA256 checksum..."
    ACTUAL="$(sha256sum "${TMP}/mediamtx.tar.gz" | awk '{print $1}')"
    [ "${ACTUAL}" = "${MEDIAMTX_SHA256}" ] || die "Checksum mismatch! Got ${ACTUAL}, expected ${MEDIAMTX_SHA256}"
    log "Checksum OK"
  fi

  tar -xzf "${TMP}/mediamtx.tar.gz" -C "${TMP}"
  install -m 0755 "${TMP}/mediamtx" "${BIN}"
  log "Installed mediamtx to ${BIN}"
fi

# --- 4. install configuration ----------------------------------------------
log "Installing configuration to ${CONF}"
# /etc/tankie may not exist on a fresh install. The later installers fix its
# owner and mode (root:<user> 1775).
mkdir -p "$(dirname "${CONF}")"
install -m 0644 "${SRC_CONF}" "${CONF}"

# --- 5. install + enable the systemd service -------------------------------
log "Installing systemd service ${SERVICE}"
install -m 0644 "${SRC_SERVICE}" "/etc/systemd/system/${SERVICE}"
systemctl daemon-reload
systemctl enable "${SERVICE}" >/dev/null 2>&1
systemctl restart "${SERVICE}"
sleep 2

# --- 6. install + enable the WiFi watchdog (timer triggers the service) ----
log "Installing WiFi watchdog (${WATCHDOG_SERVICE} + ${WATCHDOG_TIMER})"
install -m 0755 "${SRC_WATCHDOG_SCRIPT}" "${WATCHDOG_SCRIPT}"
install -m 0644 "${SRC_WATCHDOG}" "/etc/systemd/system/${WATCHDOG_SERVICE}"
install -m 0644 "${SRC_TIMER}" "/etc/systemd/system/${WATCHDOG_TIMER}"
systemctl daemon-reload
systemctl enable "${WATCHDOG_TIMER}" >/dev/null 2>&1
systemctl restart "${WATCHDOG_TIMER}"
sleep 1

# --- 7. install the ESP8266 toolchain (arduino-cli + esp8266 core) ---------
# build.sh needs arduino-cli (to compile), the esp8266 core (which ships the
# xtensa toolchain, esptool for flash_serial.sh, and mklittlefs for the LittleFS data
# partition) and the external libraries the sketch includes (see ESP_LIBS below).
# Install them on a fresh system so the ESP build/flash path is out of the box.
# Best-effort: a network hiccup warns but does not abort the mediamtx setup;
# a missing library is reported loudly, in section 7 and again at the end.
ESP_LIBS_MISSING=()   # filled by the library check below; reported at the end
ARDUINO_CLI="$(command -v arduino-cli || true)"
if [ -z "${ARDUINO_CLI}" ]; then
  log "arduino-cli not found — installing ${ARDUINO_CLI_VERSION} to ${ARDUINO_CLI_BIN} …"
  # Pick the pinned release asset for this machine: 64-bit Pi OS = aarch64,
  # 32-bit Pi OS = armv7l, x86_64 for dev hosts. (The mediamtx block above only
  # pins arm64.) Anything else falls through to a manual-install warning.
  ARDUINO_CLI_ASSET=""
  ARDUINO_CLI_SHA256=""
  case "$(uname -m)" in
    aarch64|arm64) ARDUINO_CLI_ASSET="Linux_ARM64"; ARDUINO_CLI_SHA256="${ARDUINO_CLI_SHA256_ARM64}" ;;
    armv7l)        ARDUINO_CLI_ASSET="Linux_ARMv7"; ARDUINO_CLI_SHA256="${ARDUINO_CLI_SHA256_ARMV7}" ;;
    x86_64)        ARDUINO_CLI_ASSET="Linux_64bit"; ARDUINO_CLI_SHA256="${ARDUINO_CLI_SHA256_X86_64}" ;;
    *) : ;;
  esac
  if [ -z "${ARDUINO_CLI_ASSET}" ]; then
    warn "no pinned arduino-cli build for '$(uname -m)' — install it manually for the ESP build/flash path"
  else
    ARDUINO_CLI_URL="https://github.com/arduino/arduino-cli/releases/download/v${ARDUINO_CLI_VERSION}/arduino-cli_${ARDUINO_CLI_VERSION}_${ARDUINO_CLI_ASSET}.tar.gz"
    ACLI_TMP="$(mktemp -d)"
    DOWNLOADED=0
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL -o "${ACLI_TMP}/arduino-cli.tar.gz" "${ARDUINO_CLI_URL}" && DOWNLOADED=1
    elif command -v wget >/dev/null 2>&1; then
      wget -q -O "${ACLI_TMP}/arduino-cli.tar.gz" "${ARDUINO_CLI_URL}" && DOWNLOADED=1
    else
      warn "curl/wget not available — cannot download arduino-cli; install it manually for the ESP build/flash path"
    fi
    if [ "${DOWNLOADED}" -ne 1 ]; then
      warn "arduino-cli download failed — the ESP build/flash helpers will not work until you install it"
    else
      # A checksum mismatch is fatal: never install a binary we could not verify.
      log "Verifying SHA256 checksum of arduino-cli..."
      ACTUAL="$(sha256sum "${ACLI_TMP}/arduino-cli.tar.gz" | awk '{print $1}')"
      [ "${ACTUAL}" = "${ARDUINO_CLI_SHA256}" ] || die "arduino-cli checksum mismatch! Got ${ACTUAL}, expected ${ARDUINO_CLI_SHA256}"
      log "Checksum OK"
      tar -xzf "${ACLI_TMP}/arduino-cli.tar.gz" -C "${ACLI_TMP}" arduino-cli
      install -m 0755 "${ACLI_TMP}/arduino-cli" "${ARDUINO_CLI_BIN}"
      ARDUINO_CLI="${ARDUINO_CLI_BIN}"
      log "Installed arduino-cli to ${ARDUINO_CLI_BIN}"
    fi
  fi
fi
[ -n "${ARDUINO_CLI}" ] || warn "arduino-cli still missing — skipping the esp8266 core install"

if [ -n "${ARDUINO_CLI}" ]; then
  # Register the esp8266 board index (idempotent; it is the arduino-cli default).
  ESP8266_INDEX="http://arduino.esp8266.com/stable/package_esp8266com_index.json"
  if ! "${ARDUINO_CLI}" config get board_manager.additional_urls 2>/dev/null | grep -qF "${ESP8266_INDEX}"; then
    log "Adding the esp8266 board index to arduino-cli …"
    "${ARDUINO_CLI}" config add board_manager.additional_urls "${ESP8266_INDEX}" \
      || warn "could not add the esp8266 board index"
  fi
  # Install the esp8266 core (a no-op if already installed). This pulls in the
  # xtensa toolchain, esptool, and mklittlefs that build.sh / flash_serial.sh need.
  log "Ensuring the esp8266 core is installed (arduino-cli core install esp8266:esp8266) …"
  "${ARDUINO_CLI}" core install esp8266:esp8266 \
    || warn "esp8266 core install failed — the ESP build/flash helpers will not work until you install it"
  # External libraries the sketch #includes (tankie/tankie.ino). Servo, EEPROM,
  # LittleFS, FS and ESP8266WiFi come from the esp8266 core and are not listed.
  # ElegantOTA is pinned to 4.x because flash_ota.sh drives the 4.x HTTP API
  # (issue #44 D). Installed as root, so they land in /root/Arduino/libraries,
  # which is where `sudo build.sh` looks. Idempotent: a re-run at the same
  # version is a no-op.
  ESP_LIBS=(
    "ElegantOTA@${ELEGANTOTA_VERSION}"
    "ESPAsyncTCP@${ESPASYNCTCP_VERSION}"
    "ESPAsyncWebServer@${ESPASYNCWEBSERVER_VERSION}"
  )
  log "Installing the ESP firmware libraries (${ESP_LIBS[*]}) …"
  "${ARDUINO_CLI}" lib update-index 2>/dev/null \
    || warn "could not refresh the library index — the library pins may use a cached index"
  for spec in "${ESP_LIBS[@]}"; do
    "${ARDUINO_CLI}" lib install "${spec}" \
      || warn "library ${spec} install failed — run: arduino-cli lib install ${spec}"
  done
  # Verify: an install that failed (or was skipped) must not stay silent.
  # The pinned version must be in the "Installed" column of that library's row
  # (not "Available": that column shows the pin even when an older copy is installed).
  ESP_LIB_LIST="$("${ARDUINO_CLI}" lib list 2>/dev/null || true)"
  for spec in "${ESP_LIBS[@]}"; do
    name="${spec%@*}"
    version="${spec#*@}"
    if ! printf '%s\n' "${ESP_LIB_LIST}" | awk -v n="${name}" -v v="${version}" '
         NR == 1 { col = 2; for (i = 2; i <= NF; i++) if ($i == "Installed") col = i; next }
         $1 == n && $col == v { found = 1 }
         END { exit !found }'; then
      ESP_LIBS_MISSING+=("${spec}")
      warn "MISSING library ${spec} — firmware build will fail (#include of ${name}). Fix: arduino-cli lib install ${spec}"
    fi
  done
  if [ "${#ESP_LIBS_MISSING[@]}" -eq 0 ]; then
    log "ESP firmware libraries present: ${ESP_LIBS[*]}"
  fi
fi

# --- 8. install the ESP8266 build/flash helpers ----------------------------
log "Installing ESP8266 firmware helpers (tankie-build, tankie-flash, tankie-flash-ota, tankie-flash-ota-test)"
[ -f "${SRC_ESP_BUILD}" ] || die "build.sh not found next to setup.sh: ${SRC_ESP_BUILD}"
[ -f "${SRC_ESP_FLASH}" ] || die "flash_serial.sh not found next to setup.sh: ${SRC_ESP_FLASH}"
[ -f "${SRC_ESP_FLASH_OTA}" ] || die "flash_ota.sh not found next to setup.sh: ${SRC_ESP_FLASH_OTA}"
[ -f "${SRC_ESP_FLASH_OTA_TEST}" ] || die "tests/manual/flash_ota_test.sh not found: ${SRC_ESP_FLASH_OTA_TEST}"
install -m 0755 "${SRC_ESP_BUILD}" "${ESP_BUILD_SCRIPT}"
install -m 0755 "${SRC_ESP_FLASH}" "${ESP_FLASH_SCRIPT}"
install -m 0755 "${SRC_ESP_FLASH_OTA}" "${ESP_FLASH_OTA_SCRIPT}"
install -m 0755 "${SRC_ESP_FLASH_OTA_TEST}" "${ESP_FLASH_OTA_TEST_SCRIPT}"

# The installed scripts resolve the sketch relative to their own location,
# which is /usr/local/bin — so point them at the canonical checkout.
# Existing env files are preserved (idempotent re-runs).
mkdir -p /var/lib/tankie/flash "$(dirname "${ESP_ENV}")"
# flash.env is sourced as root by the flash scripts (#199 follow-up), so only a
# root-owned regular file may sit there. A symlink is a planted name: remove the
# name (not its target) and write our own file. Anything else odd: stop.
if [ -L "${ESP_ENV}" ]; then
  warn "removing symlink ${ESP_ENV}: only a root-owned regular file may be sourced as root"
  rm -f -- "${ESP_ENV}"
fi
if [ -e "${ESP_ENV}" ] && { [ ! -f "${ESP_ENV}" ] || [ "$(stat -c %u "${ESP_ENV}")" != 0 ]; }; then
  die "${ESP_ENV} exists but is not a root-owned regular file; remove it and re-run setup.sh"
fi
if [ ! -f "${ESP_ENV}" ]; then
  # Prefer the checkout this setup.sh was run from, then common locations.
  if [ -f "${SCRIPT_DIR}/../tankie/tankie.ino" ]; then
    CHECKOUT="$(cd "${SCRIPT_DIR}/.." && pwd)"
  elif [ -d /opt/tankie ]; then
    CHECKOUT=/opt/tankie
  elif [ -d /root/Tankie ]; then
    CHECKOUT=/root/Tankie
  else
    CHECKOUT=/opt/tankie
    warn "No Tankie checkout found — adjust TANKIE_SKETCH_DIR in ${ESP_ENV} once you clone the repo"
  fi
  # Written by root into a root-made temp file, then renamed into place.
  ESP_ENV_TMP="$(mktemp "${ESP_ENV}.XXXXXX")"
  cat > "${ESP_ENV_TMP}" <<ENVEOF
# Tankie ESP8266 build/flash overrides (sourced by tankie-build / tankie-flash)
TANKIE_SKETCH_DIR=${CHECKOUT}/tankie
TANKIE_FLASH_DIR=/var/lib/tankie/flash
ENVEOF
  # Issue #199 (part 2): OTA_PASS may be in this file, so only root may read it.
  chown root:root "${ESP_ENV_TMP}"
  chmod 0600 "${ESP_ENV_TMP}"
  mv -f -- "${ESP_ENV_TMP}" "${ESP_ENV}"
  log "ESP8266 env written: ${ESP_ENV} (TANKIE_SKETCH_DIR=${CHECKOUT}/tankie)"
else
  log "ESP8266 env already present: ${ESP_ENV} (left untouched)"
fi
# Keep the mode private on every run, also for a file an older setup.sh wrote
# as 0644 (issue #199, part 2). Only the mode and owner change; the content stays.
chown root:root "${ESP_ENV}"
chmod 0600 "${ESP_ENV}"

# flash.conf: the flash scripts' defaults. The installed copies run from
# /usr/local/bin, where the checkout's conf/ is not next to them, so they read
# /etc/tankie/flash.conf. Same policy as serial_bridge.yaml: installed only if
# absent (admin edits survive a re-run); --reset-config backs it up and replaces it.
# It is root-owned and 0644 (the flash scripts source it as root), so keep secrets
# out of it: OTA_PASS belongs in flash.env, which is 0600.
if [ "${RESET_CONFIG}" -eq 1 ] && { [ -e "${ESP_CONF}" ] || [ -L "${ESP_CONF}" ]; }; then
  ESP_CONF_BAK="$(mktemp "${ESP_CONF}.bak.XXXXXX")"   # O_EXCL, root: no predictable name
  cp -P --remove-destination -- "${ESP_CONF}" "${ESP_CONF_BAK}"   # -P: copy a symlink as a link, never its target
  if [ -f "${ESP_CONF_BAK}" ] && [ ! -L "${ESP_CONF_BAK}" ]; then chmod 0644 -- "${ESP_CONF_BAK}"; fi
  log "  flash.conf backed up to ${ESP_CONF_BAK}"
  rm -f -- "${ESP_CONF}"
fi
if [ -L "${ESP_CONF}" ]; then
  warn "removing symlink ${ESP_CONF}: only a root-owned regular file may be sourced as root"
  rm -f -- "${ESP_CONF}"
fi
if [ ! -e "${ESP_CONF}" ]; then
  install -m 0644 "${SRC_ESP_CONF}" "${ESP_CONF}"
  log "flash.conf installed to ${ESP_CONF}"
else
  if [ ! -f "${ESP_CONF}" ] || [ "$(stat -c %u "${ESP_CONF}")" != 0 ]; then
    die "${ESP_CONF} exists but is not a root-owned regular file; remove it and re-run setup.sh"
  fi
  log "flash.conf already present: ${ESP_CONF} (left untouched — pass --reset-config to replace it)"
fi
# Owner root; strip group/world write only. A fresh install is already 0644
# (install -m 0644 above); an admin's own mode (e.g. 0600) is kept.
chown root:root "${ESP_CONF}"
chmod go-w "${ESP_CONF}"

# --- 8b. install the serial bridge (issue #53) ------------------------------
# The Pi-side serial control link to the ESP8266 (bridge.py daemon + CLI),
# installed system-wide so the runtime does not depend on a repo checkout
# location: daemon -> /usr/local/lib/tankie, CLI -> /usr/local/bin, config ->
# /etc/tankie/serial_bridge.yaml, unit -> /etc/systemd/system.
log "Installing the serial bridge (issue #53) …"
if [ ! -f "${SER_SETUP}" ]; then
  die "setup-serial.sh not found next to setup.sh: ${SER_SETUP}"
fi
"${SER_SETUP}" "${SER_SETUP_ARGS[@]}"

# --- 8c. install the serial-bridge configuration ---------------------------
# /etc/tankie is the runtime home for all Pi config (issue #53): the template
# from the checkout is installed only if the file is missing, so admin edits
# (auto_profile tuning, port changes) survive a re-run. --reset-config is the
# escape hatch: when forwarded, the existing file is backed up (under an
# unpredictable name, see the backup lines below) and the template replaces it.
if [ "${RESET_CONFIG}" -eq 1 ]; then
  if [ -f "${TANKIE_SER_CONF}" ]; then
    BACKUP="$(mktemp "${TANKIE_SER_CONF}.bak.XXXXXX")"   # O_EXCL, root: no predictable name
    cp -P --remove-destination -- "${TANKIE_SER_CONF}" "${BACKUP}"   # -P: copy a symlink as a link, never its target
    if [ -f "${BACKUP}" ] && [ ! -L "${BACKUP}" ]; then chmod 0644 -- "${BACKUP}"; fi
    log "  serial-bridge config backed up to ${BACKUP}"
  fi
  log "Installing serial-bridge configuration to ${TANKIE_SER_CONF} (reset requested)"
  install -m 0644 "${SRC_SERIAL_YAML}" "${TANKIE_SER_CONF}"
else
  if [ ! -f "${TANKIE_SER_CONF}" ]; then
    install -m 0644 "${SRC_SERIAL_YAML}" "${TANKIE_SER_CONF}"
    log "Serial-bridge configuration installed to ${TANKIE_SER_CONF}"
  else
    log "Serial-bridge configuration already present at ${TANKIE_SER_CONF} (left untouched — pass --reset-config to replace it)"
  fi
fi
# The config tab (#199) saves this file as the bridge's user: give it that owner,
# the same as setup-serial.sh does. Only this file: mediamtx.yml and flash.env stay root's.
chown "${TANKIE_SER_RUN_USER}:${TANKIE_SER_RUN_USER}" "${TANKIE_SER_CONF}" \
  || warn "could not give ${TANKIE_SER_CONF} to ${TANKIE_SER_RUN_USER} (the config tab cannot save it)"

# --- 8d. install the AI brain (issue #191) ----------------------------------
# The brain (python3 -m brain) as tankie-brain.service: package and venv under
# /usr/local/lib/tankie, config /etc/tankie/brain.yaml (kept unless
# --reset-config). It is enabled, and started only when the bridge is active
# and LocalAI answers (see setup-brain.sh).
log "Installing the AI brain (issue #191) …"
# The brain is optional: a failure (offline pip, missing wheel, full disk) warns
# and the rest of setup.sh still runs. Step 9 reports the result.
BRAIN_INSTALLED=0
if [ ! -f "${BRAIN_SETUP}" ]; then
  warn "setup-brain.sh not found: ${BRAIN_SETUP} — AI brain not installed"
elif bash "${BRAIN_SETUP}" "${BRAIN_SETUP_ARGS[@]}"; then
  BRAIN_INSTALLED=1
else
  warn "AI brain install failed — re-run: sudo bash ${BRAIN_SETUP}"
fi

# --- 8e. Pi UI (issue #197) -------------------------------------------------
# The FastAPI control/config page (tankie-ui.service) with its own venv,
# /etc/tankie/ui.yaml (installed only if absent) and the tankie-ui CLI.
# Non-fatal: a failure here warns and the rest of the Pi setup continues.
UI_SETUP="${SCRIPT_DIR}/ui/setup-ui.sh"
if [ -f "${UI_SETUP}" ]; then
  log "Installing the Pi UI (issue #197) …"
  bash "${UI_SETUP}" || warn "Pi UI install failed (non-fatal) — re-run: sudo bash ${UI_SETUP}; check: journalctl -u tankie-ui -n 50"
else
  warn "Pi UI installer not found: ${UI_SETUP} — skipping the UI"
fi

# --- 9. verify -------------------------------------------------------------
log "Verifying installation..."
"${BIN}" --version | head -1
log "Validating configuration..."
"${BIN}" --validate-conf="${CONF}" && log "Configuration is valid" || warn "Config validation reported a warning"

if systemctl is-active --quiet "${SERVICE}"; then
  log "Service '${SERVICE}' is active."
else
  warn "Service '${SERVICE}' is not active — check: journalctl -u ${SERVICE} -n 50"
fi

if systemctl is-active --quiet "${WATCHDOG_TIMER}"; then
  log "WiFi watchdog timer is active (checks wlan0 every 60s, first check 90s after boot)."
else
  warn "WiFi watchdog timer is not active — check: systemctl status ${WATCHDOG_TIMER}"
fi

if [ -x "${ESP_BUILD_SCRIPT}" ] && [ -x "${ESP_FLASH_SCRIPT}" ] && [ -x "${ESP_FLASH_OTA_SCRIPT}" ] && [ -x "${ESP_FLASH_OTA_TEST_SCRIPT}" ]; then
  log "ESP8266 helpers installed: ${ESP_BUILD_SCRIPT}, ${ESP_FLASH_SCRIPT}, ${ESP_FLASH_OTA_SCRIPT}, ${ESP_FLASH_OTA_TEST_SCRIPT}"
else
  warn "ESP8266 helpers missing — check /usr/local/bin/tankie-{build,flash,flash-ota,flash-ota-test}"
fi

if ls -d "${HOME}"/.arduino15/packages/esp8266/tools/mklittlefs/*/mklittlefs >/dev/null 2>&1; then
  log "esp8266 core + mklittlefs present (LittleFS data partition build ready)"
else
  warn "esp8266 core / mklittlefs not found — the LittleFS data partition build will be skipped until you run: arduino-cli core install esp8266:esp8266"
fi

# Repeat a missing firmware library here too: the section 7 warning scrolls
# past a long install log, and tankie-build fails without these.
if [ "${#ESP_LIBS_MISSING[@]}" -gt 0 ]; then
  for spec in "${ESP_LIBS_MISSING[@]}"; do
    warn "ESP library NOT installed: ${spec} — tankie-build will fail. Run: sudo arduino-cli lib install ${spec}"
  done
fi

# AI brain verify (issue #191): reports "not installed" when the brain step
# failed, even if some of its files are already on disk.
if [ "${BRAIN_INSTALLED}" -eq 1 ] && [ -f "${TANKIE_BRAIN_UNIT}" ] && [ -f "${TANKIE_SER_DIR}/brain/__main__.py" ] && [ -x "${TANKIE_SER_DIR}/venv/bin/python" ]; then
  log "AI brain installed: ${TANKIE_BRAIN_UNIT} (package ${TANKIE_SER_DIR}/brain, venv ${TANKIE_SER_DIR}/venv)"
else
  warn "AI brain NOT installed (or failed) — re-run: sudo bash ${BRAIN_SETUP}"
fi

# Serial bridge verify (issue #53)
if [ -x "${TANKIE_SER_CLI}" ] && [ -f "${TANKIE_SER_UNIT}" ] && [ -f "${TANKIE_SER_CONF}" ] && [ -f "${TANKIE_SER_DIR}/bridge.py" ]; then
  log "Serial bridge installed: ${TANKIE_SER_CLI} (daemon ${TANKIE_SER_DIR}/bridge.py, config ${TANKIE_SER_CONF})"
else
  warn "serial-bridge install incomplete — check ${TANKIE_SER_CLI}"
fi

# Show the live path status (camera will be 'ready' only once a client connects)
if command -v curl >/dev/null 2>&1; then
  log "Current path status (via local API):"
  curl -fsS http://127.0.0.1:9997/v3/paths/list 2>/dev/null | head -c 400 || true
  echo
fi

log "Done."

# --- final summary ----------------------------------------------------------
# One block, printed last so the warnings above are read first. Sections are
# fixed in order; text is plain (no emoji). Colour only on a terminal, so a
# pipe or log file gets clean text. Every IPv4 address from hostname -I is
# listed; <pi-ip> is shown only when there is none.
print_summary() {
  local bold="" reset="" yellow="" host="" port="" ip_list="" addr label first
  local ip_arr=() ip="" cam_host
  if [ -t 1 ]; then bold=$'\033[1m'; reset=$'\033[0m'; yellow=$'\033[1;33m'; fi

  # section <title>: bold title over a plain dashed underline
  section() {
    printf '\n%s%s%s\n' "${bold}" "$1" "${reset}"
    printf '%s\n' "${1//?/-}"
  }

  ip_list="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+(\.[0-9]+){3}$' || true)"
  if [ -n "${ip_list}" ]; then
    mapfile -t ip_arr <<< "${ip_list}"
  fi
  ip="${ip_arr[0]:-}"
  cam_host="${ip:-<pi-ip>}"
  host="$(hostname 2>/dev/null || true)"
  host="${host%%.*}"   # short name: the mDNS name is <short>.local
  host="${host:-raspberrypi}"
  # The UI port comes from /etc/tankie/ui.yaml (default 8090).
  port="$(sed -n 's/^port:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "${UI_CONF}" 2>/dev/null | head -n 1 || true)"
  port="${port:-8090}"

  printf '\n'
  log "Setup summary"

  section "1. Web UI (start here)"
  if [ -x "${UI_CLI}" ] && [ -f "${TANKIE_UI_UNIT}" ]; then
    if [ "${#ip_arr[@]}" -eq 0 ]; then
      printf '  %-14s %s\n' "URL" "http://<pi-ip>:${port}/   (no IPv4 address found: see hostname -I)"
    else
      first=1
      for addr in "${ip_arr[@]}"; do
        label=""
        if [ "${first}" -eq 1 ]; then label="URL"; first=0; fi
        printf '  %-14s http://%s:%s/\n' "${label}" "${addr}" "${port}"
      done
    fi
    printf '  %-14s http://%s.local:%s/   (works where mDNS does)\n' "By name" "${host}" "${port}"
    printf '  %-14s %s\n' "Login" "Tankie / Tankie (the default: change it on first use)"
    printf '  %-14s %s\n' "Change login" "sudo tankie-ui set-password"
    printf '  %-14s %s\n' "" "sudo systemctl restart tankie-ui   (after set-password)"
  else
    printf '  %sWARNING: the Pi UI is NOT installed (tankie-ui not found). Re-run: sudo bash %s%s\n' \
      "${yellow}" "${UI_SETUP}" "${reset}"
  fi

  section "2. Camera / video streams"
  printf '  %-22s %s\n' "Human, WebRTC" "http://${cam_host}:8889/cam/"
  printf '  %-22s %s\n' "Human, LL-HLS" "http://${cam_host}:8888/cam/index.m3u8"
  printf '  %-22s %s\n' "Human, RTSP" "rtsp://${cam_host}:8554/cam"
  printf '  %-22s %s\n' "AI capture, RTSP" "rtsp://${cam_host}:8554/cam_low   (H.264, OpenCV/ffmpeg)"
  printf '  %-22s %s\n' "AI capture, LL-HLS" "http://${cam_host}:8888/cam_low/index.m3u8"
  printf '  %-22s %s\n' "Client online?" "curl -s http://127.0.0.1:9997/v3/paths/list"

  section "3. Driving & ESP8266 firmware"
  printf '  %-30s %s\n' "tankie-serial drive" "drive, e.g. --speed 50 --steer 0"
  printf '  %-30s %s\n' "tankie-serial state" "show the bridge state"
  printf '  %-30s %s\n' "tankie-serial stop" "stop the motors"
  printf '  %-30s %s\n' "sudo tankie-build" "firmware + LittleFS data partition"
  printf '  %-30s %s\n' "sudo tankie-flash" "flash over USB (CH340, /dev/ttyUSB0)"
  printf '  %-30s %s\n' "sudo tankie-flash-ota" "flash over WiFi (ElegantOTA)"
  printf '  %-30s %s\n' "sudo tankie-flash-ota-test" "joins the tankie-esp AP, runs the OTA, restores WiFi"
  printf '  %-30s %s\n' "" "OTA login: Tankie / Tankie by default. Set OTA_USER and"
  printf '  %-30s %s\n' "" "OTA_PASS in /etc/tankie/flash.env (root-only, 0600); docs/ota.md"

  section "4. Services (status / logs)"
  printf '  %-18s %-38s %s\n' "Service" "Status" "Logs"
  printf '  %-18s %-38s %s\n' "mediamtx" "systemctl status mediamtx" "journalctl -u mediamtx -f"
  printf '  %-18s %-38s %s\n' "tankie-serial" "systemctl status tankie-serial" "journalctl -u tankie-serial -f"
  printf '  %-18s %-38s %s\n' "tankie-brain" "systemctl status tankie-brain" "journalctl -u tankie-brain -f"
  printf '  %-18s %-38s %s\n' "tankie-ui" "systemctl status tankie-ui" "journalctl -u tankie-ui -f"
  printf '  %-18s %-38s %s\n' "wlan0-watchdog" "systemctl status wlan0-watchdog.timer" "journalctl -u wlan0-watchdog -f"
  printf '  %-18s %s\n' "Disable watchdog" "sudo systemctl disable --now wlan0-watchdog.timer"
  printf '  %-18s %s\n' "Restart a service" "sudo systemctl restart <service>   (after editing its config)"
  printf '  %-18s %s\n' "Config files" "/etc/tankie/: mediamtx.yml, serial_bridge.yaml, brain.yaml, ui.yaml, flash.conf, flash.env"

  section "5. Notes"
  printf '  %s\n' "If you just enabled the camera for the first time, reboot once so the"
  printf '  %s\n' "camera driver loads and /dev/video0 appears."
}
print_summary

