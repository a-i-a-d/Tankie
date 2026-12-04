// Serial control protocol (NDJSON over UART0) — issue #29.
//
// Implementation of the SerialProto class declared in serialproto.h.
// All command validation + clamping happens here, so the ESP8266 is the
// single, hardened entry point for motor/servo control (issue #29 §3).
//
// Design notes:
//   * Non-blocking: loop() only reads whatever bytes are available on
//     Serial and accumulates them into lineBuf_. No delay() calls. The
//     sweep (issue #31) is stepped from loop() the same way.
//   * JSON parsing is a small, self-contained field extractor (no
//     ArduinoJson dependency) — see jsonGetString/jsonIntField below.
//   * All emission goes through emit() which appends a newline, so every
//     message is a complete NDJSON line.

#include "serialproto.h"
#include "netstate.h"
#include "wificfg.h"        // issue #56: WiFi config codec (EEPROM sector)
#include <ESP8266WiFi.h>    // issue #56: ESP.restart() (no-op in the host shim)

#include <string.h>
#include <stdio.h>

#include "batt.h"

#include <Servo.h>   // full Servo definition (ESP core / tests/shims)

// ---------------------------------------------------------------------------
// Construction / begin / loop
// ---------------------------------------------------------------------------

SerialProto::SerialProto(TankDrive* tank, Servo* panServo, Servo* tiltServo,
                         float (*getBattery)(float R1, float R2),
                         float R1, float R2)
{
  tank_       = tank;
  panServo_   = panServo;
  tiltServo_  = tiltServo;
  getBattery_ = getBattery;
  R1_         = R1;
  R2_         = R2;

  lineLen_ = 0;
  lineOverflow_ = false;
  seq_ = 0;
  hasCmdId_ = false;
  cmdId_ = 0;
  watchdogFired_ = false;
  rebootPending_ = false;
  lastDriveCmdMs_ = 0;
  lastStateBroadcastMs_ = 0;
  speed_ = 0;
  steer_ = 0;
  pan_ = 90;
  tilt_ = 90;
  sweepActive_ = false;
  sweepAxis_ = 0;
  from_ = 0;
  to_ = 0;
  steps_ = 0;
  stepIdx_ = 0;
  nextStepMs_ = 0;
}

void SerialProto::begin() {
  lineLen_ = 0;
  lineOverflow_ = false;
  seq_ = 0;
  watchdogFired_ = false;
  rebootPending_ = false;
  lastDriveCmdMs_ = millis();
  lastStateBroadcastMs_ = millis();
  speed_ = 0;
  steer_ = 0;
  pan_ = 90;
  tilt_ = 90;
  sweepActive_ = false;
  emitHello();
}

void SerialProto::haltForReboot() {
  tank_->setSpeed(0);
  tank_->setSteer(0);
  speed_ = 0;
  steer_ = 0;
  if (preRebootHook_) preRebootHook_();
}

void SerialProto::loop() {
  // Issue #56: a set_wifi save/reset (or an explicit reboot) is pending.
  // Delay so the ack reaches the Pi, then reboot (mirrors WiFiManager::loop()
  // after a config save). The host shim's ESP.restart() is a no-op, so the
  // unit tests stay safe.
  if (rebootPending_) {
    // Issue #153: stop the motors before the delay (loop() does not run
    // during it, but SDK callbacks such as Wi-Fi events do). setSpeed /
    // setSteer drive the H-bridge immediately.
    haltForReboot();
    delay(SERIAL_WIFI_REBOOT_DELAY_MS);
    haltForReboot();   // re-apply right before the restart
    ESP.restart();
    return;   // on the target this never returns
  }
  readSerial();
  checkWatchdog();
  stepSweep();
  // ~1 Hz state broadcast (reuses the existing 1 s battery interval idea).
  unsigned long now = millis();
  if (now - lastStateBroadcastMs_ >= 1000UL) {
    lastStateBroadcastMs_ = now;
    emitState();
  }
}

// ---------------------------------------------------------------------------
// Line reader
// ---------------------------------------------------------------------------

void SerialProto::readSerial() {
  while (Serial.available() > 0) {
    int c = Serial.read();
    if (c < 0) break;
    char ch = (char)c;
    if (ch == '\n') {
      if (lineOverflow_) {
        // issue #158: the line did not fit lineBuf_. Its head is missing,
        // so it must not run. Drop it and tell the Pi.
        lineOverflow_ = false;
        lineLen_ = 0;
        emitError("overflow", NULL);
      } else if (lineLen_ > 0) {
        lineBuf_[lineLen_] = '\0';
        // Trim a trailing '\r' (CRLF tolerance).
        size_t n = lineLen_;
        if (n > 0 && lineBuf_[n - 1] == '\r') {
          lineBuf_[n - 1] = '\0';
          n--;
        }
        handleLine(lineBuf_, n);
        lineLen_ = 0;
      }
    } else if (lineOverflow_) {
      // Already overflowed: discard until the newline.
    } else if (lineLen_ < sizeof(lineBuf_) - 1) {
      lineBuf_[lineLen_++] = ch;
    } else if (ch != '\r') {
      // The 256th byte or later: a '\r' is not counted, so a 255-byte line
      // with CRLF endings still fits (the '\r' is trimmed at dispatch).
      lineOverflow_ = true;
    }
  }
}

void SerialProto::injectLine(const char* line) {
  if (!line) return;
  size_t n = strlen(line);
  if (n > 0 && line[n - 1] == '\r') n--;
  if (n >= sizeof(lineBuf_)) {
    emitError("overflow", NULL);   // issue #158: same rule as readSerial()
  } else if (n > 0) {
    memcpy(lineBuf_, line, n);
    lineBuf_[n] = '\0';
    handleLine(lineBuf_, n);
  }
}

// ---------------------------------------------------------------------------
// Command dispatch
// ---------------------------------------------------------------------------

void SerialProto::handleLine(const char* line, size_t len) {
  // Issue #137: an optional integer "id" is echoed in the ack/error that
  // answers this line, so the Pi can match a reply to its request. Lines
  // without an id (the Pi's keep-alive drive, older Pi builds) get replies
  // without one. The flag is cleared on every exit path via dispatchLine().
  hasCmdId_ = (jsonIntField(line, "id", &cmdId_) == JSON_INT_OK);
  dispatchLine(line, len);
  hasCmdId_ = false;
}

void SerialProto::dispatchLine(const char* line, size_t len) {
  (void)len;
  // Only accept lines that look like a JSON object.
  if (line[0] != '{') return;

  char cmd[16];
  if (!jsonGetString(line, "cmd", cmd, sizeof(cmd))) return;

  if (strcmp(cmd, "drive") == 0) {
    int speed = 0, steer = 0;
    JsonIntStatus sp = jsonIntField(line, "speed", &speed);
    JsonIntStatus st = jsonIntField(line, "steer", &steer);
    // Issue #159: a present but invalid/overflowing value is rejected like an
    // out-of-range one (the command does not run). Only a truly absent key
    // keeps the partial-drive behaviour (missing axis = 0).
    if (sp == JSON_INT_INVALID) { emitError("range", "speed"); return; }
    if (st == JSON_INT_INVALID) { emitError("range", "steer"); return; }
    if (sp == JSON_INT_ABSENT && st == JSON_INT_ABSENT) {
      emitError("missing", "speed");
      return;
    }
    handleDrive(speed, steer);
  } else if (strcmp(cmd, "pan") == 0) {
    int angle = 0;
    JsonIntStatus s = jsonIntField(line, "angle", &angle);
    if (s == JSON_INT_INVALID) { emitError("range", "angle"); return; }
    if (s == JSON_INT_ABSENT) { emitError("missing", "angle"); return; }
    handlePan(angle);
  } else if (strcmp(cmd, "tilt") == 0) {
    int angle = 0;
    JsonIntStatus s = jsonIntField(line, "angle", &angle);
    if (s == JSON_INT_INVALID) { emitError("range", "angle"); return; }
    if (s == JSON_INT_ABSENT) { emitError("missing", "angle"); return; }
    handleTilt(angle);
  } else if (strcmp(cmd, "pan-rel") == 0) {
    int delta = 0;
    JsonIntStatus s = jsonIntField(line, "delta", &delta);
    if (s == JSON_INT_INVALID) { emitError("range", "delta"); return; }
    if (s == JSON_INT_ABSENT) { emitError("missing", "delta"); return; }
    handlePanRel(delta);
  } else if (strcmp(cmd, "tilt-rel") == 0) {
    int delta = 0;
    JsonIntStatus s = jsonIntField(line, "delta", &delta);
    if (s == JSON_INT_INVALID) { emitError("range", "delta"); return; }
    if (s == JSON_INT_ABSENT) { emitError("missing", "delta"); return; }
    handleTiltRel(delta);
  } else if (strcmp(cmd, "center") == 0) {
    handleCenter();
  } else if (strcmp(cmd, "sweep") == 0) {
    char axis[8];
    if (!jsonGetString(line, "axis", axis, sizeof(axis))) {
      emitError("missing", "axis");
      return;
    }
    int from = 0, to = 0, steps = 0;
    const char* names[3] = {"from", "to", "steps"};
    int* vals[3] = {&from, &to, &steps};
    for (int i = 0; i < 3; i++) {
      JsonIntStatus s = jsonIntField(line, names[i], vals[i]);
      if (s == JSON_INT_INVALID) { emitError("range", names[i]); return; }
      if (s == JSON_INT_ABSENT) { emitError("missing", names[i]); return; }
    }
    if (steps < SERIAL_SWEEP_MIN_STEPS || steps > SERIAL_SWEEP_MAX_STEPS) {
      emitError("range", "steps");
      return;
    }
    if (from < 0 || from > 180) { emitError("range", "from"); return; }
    if (to < 0 || to > 180)     { emitError("range", "to");   return; }
    if (strcmp(axis, "pan") == 0) {
      handleSweep(0, from, to, steps);
    } else if (strcmp(axis, "tilt") == 0) {
      handleSweep(1, from, to, steps);
    } else {
      emitError("range", "axis");
    }
  } else if (strcmp(cmd, "stop") == 0) {
    handleStop();
  } else if (strcmp(cmd, "set_wifi") == 0) {
    handleSetWifi(line);
  } else if (strcmp(cmd, "get_wifi") == 0) {
    handleGetWifi();
  } else if (strcmp(cmd, "reboot") == 0) {
    handleReboot();
  } else if (strcmp(cmd, "set_ota_auth") == 0) {
    handleSetOtaAuth(line);
  } else if (strcmp(cmd, "hello") == 0) {
    // Issue #212: re-send the boot hello line (same format), so a bridge that
    // restarted while the ESP kept running can learn the proto. Read-only: no
    // ack, no seq bump, no motion or state change. The hello line is the reply.
    emitHello();
  }
  // Unknown cmd (including the removed set_stream, proto 2) -> silently
  // ignore, no ack and no error (non-JSON / foreign lines coexist).
}

void SerialProto::handleDrive(int speed, int steer) {
  // Validation + clamping (issue #29 §3): speed/steer in [-255, 255].
  if (speed < -255 || speed > 255) { emitError("range", "speed"); return; }
  if (steer < -255 || steer > 255) { emitError("range", "steer"); return; }

  tank_->setSpeed(speed);
  tank_->setSteer(steer);
  speed_ = speed;
  steer_ = steer;

  seq_++;
  lastDriveCmdMs_ = millis();
  if (watchdogFired_) watchdogFired_ = false;   // re-arm on next command
  emitAck();
  emitState();   // state changed -> broadcast immediately
}

void SerialProto::handlePan(int angle) {
  if (angle < 0 || angle > 180) { emitError("range", "pan"); return; }
  sweepActive_ = false;   // an explicit pan command cancels any running sweep
  panServo_->write(angle);
  pan_ = angle;
  seq_++;
  emitAck();
  emitState();
}

void SerialProto::handleTilt(int angle) {
  if (angle < 0 || angle > 180) { emitError("range", "tilt"); return; }
  sweepActive_ = false;   // an explicit tilt command cancels any running sweep
  tiltServo_->write(angle);
  tilt_ = angle;
  seq_++;
  emitAck();
  emitState();
}

void SerialProto::handlePanRel(int delta) {
  // Relative move from the current pan (issue #31), clamped to 0..180.
  // Deltas are accepted in [-180, 180] (the full servo range) — anything
  // larger is a range error rather than a silent clamp.
  if (delta < -180 || delta > 180) { emitError("range", "delta"); return; }
  int target = pan_ + delta;
  if (target < 0) target = 0;
  if (target > 180) target = 180;
  sweepActive_ = false;   // an explicit relative move cancels any running sweep
  panServo_->write(target);
  pan_ = target;
  seq_++;
  emitAck();
  emitState();
}

void SerialProto::handleTiltRel(int delta) {
  if (delta < -180 || delta > 180) { emitError("range", "delta"); return; }
  int target = tilt_ + delta;
  if (target < 0) target = 0;
  if (target > 180) target = 180;
  sweepActive_ = false;
  tiltServo_->write(target);
  tilt_ = target;
  seq_++;
  emitAck();
  emitState();
}

void SerialProto::handleCenter() {
  // Center the camera: pan=90 AND tilt=90 in one ack (issue #31).
  sweepActive_ = false;
  panServo_->write(90);
  tiltServo_->write(90);
  pan_ = 90;
  tilt_ = 90;
  seq_++;
  emitAck();
  emitState();
}

void SerialProto::handleSweep(int axis, int from, int to, int steps) {
  // Time-based sweep (issue #31): step from `from` to `to` across `steps`
  // equally-spaced positions, spread over ~SERIAL_SWEEP_DEFAULT_MS.
  // Non-blocking: stepSweep() in loop() applies one position at a time.
  if (steps < SERIAL_SWEEP_MIN_STEPS || steps > SERIAL_SWEEP_MAX_STEPS) {
    emitError("range", "steps");
    return;
  }
  if (from < 0 || from > 180) { emitError("range", "from"); return; }
  if (to < 0 || to > 180)     { emitError("range", "to");   return; }

  sweepActive_ = true;
  sweepAxis_ = axis;
  from_ = from;
  to_ = to;
  steps_ = steps;
  stepIdx_ = 0;
  unsigned long interval = SERIAL_SWEEP_DEFAULT_MS / steps_;
  if (interval < 1) interval = 1;
  // First position applies on the very next loop() iteration (immediate),
  // the rest are spread over ~SERIAL_SWEEP_DEFAULT_MS.
  nextStepMs_ = millis();
  seq_++;
  emitAck();
}

void SerialProto::handleStop() {
  tank_->setSpeed(0);
  tank_->setSteer(0);
  speed_ = 0;
  steer_ = 0;
  sweepActive_ = false;   // stop cancels a running sweep (issue #31)
  seq_++;
  lastDriveCmdMs_ = millis();
  if (watchdogFired_) watchdogFired_ = false;   // re-arm on next command
  emitAck();
  emitState();
}

// ---------------------------------------------------------------------------
// IPv4 check (issue #56 set_wifi). Validate an IPv4 dotted-quad (the only host
// form we accept). Restricting the ip to digits + dots keeps it JSON-safe.
// ---------------------------------------------------------------------------

static bool validIpv4(const char* ip) {
  if (!ip) return false;
  int octets = 0;
  int cur = 0;
  bool inNum = false;
  for (const char* p = ip; ; p++) {
    if (*p >= '0' && *p <= '9') {
      cur = cur * 10 + (*p - '0');
      inNum = true;
      if (cur > 255) return false;
    } else if (*p == '.') {
      if (!inNum) return false;      // empty octet (leading/trailing/double .)
      octets++;
      if (octets > 3) return false;  // more than 4 octets
      cur = 0;
      inNum = false;
    } else if (*p == '\0') {
      if (!inNum) return false;      // trailing dot / empty
      octets++;
      return octets == 4;
    } else {
      return false;                  // any other character (space, quote, ...)
    }
  }
}

// ---------------------------------------------------------------------------
// set_wifi / get_wifi / reboot (issue #56)
// ---------------------------------------------------------------------------

// Issue #201 (review), #178: jsonGetString() keeps only the character after a
// backslash, so "\u00e4" would be stored as "u00e4" and "\t" as "t". For the
// set_ota_auth and set_wifi string fields only the escapes \" and \\ are
// accepted (the bridge's JSON encoder produces only these for a quote and a
// backslash). Any other escape, or a value that is not a string, returns false,
// and the caller answers range.
static bool jsonStringEscapesOk(const char* json, const char* key) {
  const char* k = SerialProto::findTopLevelKey(json, key);
  if (!k) return false;
  const char* p = k + strlen(key) + 2;   // past the key's closing quote
  while (*p == ' ' || *p == '\t') p++;
  if (*p != ':') return false;
  p++;
  while (*p == ' ' || *p == '\t') p++;
  if (*p != '"') return false;
  for (p++; *p && *p != '"'; p++) {
    if (*p == '\\') {
      const char e = p[1];
      if (e != '"' && e != '\\') return false;   // any other escape: refuse
      p++;                                         // skip the escaped character
    }
  }
  return *p == '"';
}

void SerialProto::handleSetWifi(const char* line) {
  // Issue #56: store the WiFi config in the EEPROM sector (wificfg.h) and
  // reboot to apply - the exact same path the config portal uses. A
  // "reset":true variant clears the stored Wi-Fi config (factory reset). The
  // OTA login is kept (issue #201 review).

  // --- reset variant: clear the Wi-Fi config ------------------------------
  bool reset = false;
  if (jsonGetBool(line, "reset", &reset) && reset) {
    if (!wifiCfgClearWifi()) {
      emitError("range", "reset");   // EEPROM write failed
      return;
    }
    seq_++;
    rebootPending_ = true;
    emitAck();
    return;
  }

  // --- save variant ------------------------------------------------------
  char ssid[80] = "";
  char pass[80] = "";
  char ip[24] = "";
  char gateway[24] = "";
  bool hasSsid = jsonGetString(line, "ssid", ssid, sizeof(ssid));
  bool hasPass = jsonGetString(line, "pass", pass, sizeof(pass));
  bool hasIp = jsonGetString(line, "ip", ip, sizeof(ip));
  bool hasGateway = jsonGetString(line, "gateway", gateway, sizeof(gateway));

  // ssid is required and non-empty (same as the config portal).
  if (!hasSsid || ssid[0] == '\0') {
    emitError("missing", "ssid");
    return;
  }
  // Issue #178: refuse escapes other than \" and \\ (see jsonStringEscapesOk).
  if (hasSsid && !jsonStringEscapesOk(line, "ssid")) { emitError("range", "ssid"); return; }
  if (hasPass && !jsonStringEscapesOk(line, "pass")) { emitError("range", "pass"); return; }
  // Enforce the same caps as the EEPROM blob (wificfg.h).
  if (strlen(ssid) > WIFICFG_MAX_SSID) { emitError("range", "ssid"); return; }
  if (strlen(pass) > WIFICFG_MAX_PASS) { emitError("range", "pass"); return; }
  // ip / gateway: optional. Empty or "dhcp" = DHCP (issue #56 Q3 - identical
  // to the web config UI). When a static value is given, validate it as IPv4.
  if (hasIp && ip[0] != '\0' && strcmp(ip, "dhcp") != 0 && !validIpv4(ip)) {
    emitError("range", "ip");
    return;
  }
  if (hasGateway && gateway[0] != '\0' && !validIpv4(gateway)) {
    emitError("range", "gateway");
    return;
  }

  WifiCfg cfg;
  cfg.ssid = String(ssid);
  cfg.pass = String(pass);
  cfg.ip = String(ip);
  cfg.gateway = String(gateway);

  if (!wifiCfgSaveWifi(cfg)) {   // keeps the stored OTA login (issue #201)
    emitError("range", "ssid");   // encode / EEPROM commit failed
    return;
  }

  seq_++;
  rebootPending_ = true;
  emitAck();
}

void SerialProto::handleGetWifi() {
  // Issue #56: echo the current WiFi state (ssid / mode / ip). No password
  // - echoing the stored secret over the serial link is a minor leak (Q2).
  const char* ssid = "";
  if (netState.ssid.length() > 0) ssid = netState.ssid.c_str();
  const char* mode = "sta";
  if (netState.mode.length() > 0) mode = netState.mode.c_str();
  const char* ip = "0.0.0.0";
  if (netState.ip.length() > 0) ip = netState.ip.c_str();
  emitWifi(ssid, mode, ip);
}

// ---------------------------------------------------------------------------
// set_ota_auth (issue #201)
// ---------------------------------------------------------------------------

void SerialProto::handleSetOtaAuth(const char* line) {
  // Store the OTA login in the EEPROM config blob and apply it now (no reboot).
  // Never print or echo user/pass: the reply is only an ack or an error.
  // jsonGetString() fails for a value longer than its buffer, which is
  // reported as range, so a long value is never silently cut short.
  char user[OTA_MAX_USER + 8];
  char pass[OTA_MAX_PASS + 16];
  if (!findTopLevelKey(line, "user")) { emitError("missing", "user"); return; }
  if (!jsonGetString(line, "user", user, sizeof(user))) { emitError("range", "user"); return; }
  if (!findTopLevelKey(line, "password")) { emitError("missing", "password"); return; }
  if (!jsonGetString(line, "password", pass, sizeof(pass))) { emitError("range", "password"); return; }

  if (!jsonStringEscapesOk(line, "user")) { emitError("range", "user"); return; }
  if (!jsonStringEscapesOk(line, "password")) { emitError("range", "password"); return; }
  if (!otaUserValid(user)) { emitError("range", "user"); return; }
  if (!otaPassValid(pass)) { emitError("range", "password"); return; }

  if (!wifiCfgSaveOtaAuth(user, pass)) {
    emitError("range", "user");   // EEPROM commit failed
    return;
  }
  if (otaAuthHook_) otaAuthHook_(user, pass);
  seq_++;
  emitAck();
}

void SerialProto::handleReboot() {
  // Issue #56: reboot the ESP on demand (so a Pi-only agent can restart the
  // tank without power-cycling). The ack is emitted first; loop() performs
  // the delayed reboot on the next iteration.
  seq_++;
  rebootPending_ = true;
  emitAck();
}

// ---------------------------------------------------------------------------
// Sweep stepper (issue #31)
// ---------------------------------------------------------------------------

void SerialProto::stepSweep() {
  if (!sweepActive_) return;
  unsigned long now = millis();
  if ((long)(now - nextStepMs_) < 0) return;   // wrap-safe (issue #153)

  // Apply the next position.
  int pos = from_ + (to_ - from_) * stepIdx_ / steps_;
  if (sweepAxis_ == 0) {
    panServo_->write(pos);
    pan_ = pos;
  } else {
    tiltServo_->write(pos);
    tilt_ = pos;
  }
  stepIdx_++;

  if (stepIdx_ >= steps_) {
    // Sweep complete: emit the done line and stop.
    sweepActive_ = false;
    emitSweepDone();
    emitState();
  } else {
    nextStepMs_ = now + (SERIAL_SWEEP_DEFAULT_MS / steps_);
  }
}

// ---------------------------------------------------------------------------
// Watchdog
// ---------------------------------------------------------------------------

void SerialProto::checkWatchdog() {
  if (watchdogFired_) return;
  // Issue #163: only a moving tank needs a link watchdog. While stopped
  // (speed 0, steer 0) silence is normal idle, not a link failure, so no
  // event. handleDrive() refreshes lastDriveCmdMs_ whenever the tank starts
  // moving, so the timeout always counts from the last non-zero drive.
  if (speed_ == 0 && steer_ == 0) return;
  if (millis() - lastDriveCmdMs_ > SERIAL_WATCHDOG_MS) {
    tank_->setSpeed(0);
    tank_->setSteer(0);
    speed_ = 0;
    steer_ = 0;
    watchdogFired_ = true;
    emitWatchdog();
  }
}

// ---------------------------------------------------------------------------
// Emission (ESP → Pi)
// ---------------------------------------------------------------------------

void SerialProto::emit(const char* s) {
  Serial.print(s);
  Serial.print('\n');
}

void SerialProto::emitHello() {
  char buf[96];
  snprintf(buf, sizeof(buf),
                "{\"type\":\"hello\",\"proto\":%d,\"fw\":\"%s\"}",
                (int)SERIAL_PROTO_VERSION, TANKIE_FW_VERSION);
  emit(buf);
}

// Issue #137: the optional request id is appended as `,"id":N` only while
// handling a line that carried one (hasCmdId_).
void SerialProto::emitAck() {
  char buf[96];
  if (hasCmdId_) {
    snprintf(buf, sizeof(buf), "{\"type\":\"ack\",\"seq\":%lu,\"id\":%d}", seq_, cmdId_);
  } else {
    snprintf(buf, sizeof(buf), "{\"type\":\"ack\",\"seq\":%lu}", seq_);
  }
  emit(buf);
}

void SerialProto::emitError(const char* code, const char* field) {
  char idPart[24] = "";   // ",\"id\":-2147483648" is 17 bytes + NUL
  if (hasCmdId_) snprintf(idPart, sizeof(idPart), ",\"id\":%d", cmdId_);
  char buf[128];
  if (field) {
    snprintf(buf, sizeof(buf),
                  "{\"type\":\"error\",\"seq\":%lu,\"code\":\"%s\",\"field\":\"%s\"%s}",
                  seq_, code, field, idPart);
  } else {
    snprintf(buf, sizeof(buf),
                  "{\"type\":\"error\",\"seq\":%lu,\"code\":\"%s\"%s}",
                  seq_, code, idPart);
  }
  emit(buf);
}

void SerialProto::emitWatchdog() {
  emit("{\"type\":\"watchdog\"}");
}

void SerialProto::emitSweepDone() {
  emit(sweepAxis_ == 0
       ? "{\"type\":\"sweep\",\"axis\":\"pan\",\"done\":true}"
       : "{\"type\":\"sweep\",\"axis\":\"tilt\",\"done\":true}");
}

void SerialProto::emitState() {
  float battery = getBattery_(R1_, R2_);

  // Issue #46: include the network mode + IP in the state broadcast so a
  // client can determine the ESP's IP and mode (AP vs STA) without needing
  // the boot console message. netState is set by WiFiManager on connect
  // (STA) or when the config portal AP starts; defaults to "sta"/"0.0.0.0"
  // before WiFi has been attempted. The fields are bounded strings
  // (mode in {"sta","ap"}, ip is a dotted quad) so the line always fits
  // and stays a single valid NDJSON object.
  const char* mode = "sta";
  const char* ip   = "0.0.0.0";
  if (netState.mode.length() > 0) mode = netState.mode.c_str();
  if (netState.ip.length() > 0)   ip   = netState.ip.c_str();

  char buf[256];
  snprintf(buf, sizeof(buf),
           "{\"type\":\"state\",\"seq\":%lu,\"battery\":%.2f,"
           "\"speed\":%d,\"steer\":%d,\"pan\":%d,\"tilt\":%d,"
           "\"net_mode\":\"%s\",\"net_ip\":\"%s\"}",
           seq_, battery, speed_, steer_, pan_, tilt_, mode, ip);
  emit(buf);
}

// Issue #159: write `src` as the body of a JSON string (no surrounding
// quotes) into out[0..outSize-1], NUL-terminated. '"' and '\' are escaped,
// other control characters (< 0x20) become \u00XX. Output never exceeds
// outSize-1 bytes and an escape sequence is never split, so a truncated
// value is still valid JSON. Returns the number of bytes written.
static size_t jsonEscapeTo(char* out, size_t outSize, const char* src) {
  if (!out || outSize == 0) return 0;
  static const char kHex[] = "0123456789abcdef";
  size_t o = 0;
  for (const char* s = src; s && *s; s++) {
    unsigned char c = (unsigned char)*s;
    char esc[6];
    size_t n;
    if (c == '"' || c == '\\') {
      esc[0] = '\\'; esc[1] = (char)c; n = 2;
    } else if (c < 0x20) {
      esc[0] = '\\'; esc[1] = 'u'; esc[2] = '0'; esc[3] = '0';
      esc[4] = kHex[c >> 4]; esc[5] = kHex[c & 0x0f]; n = 6;
    } else {
      esc[0] = (char)c; n = 1;
    }
    if (o + n > outSize - 1) break;   // no room: stop before a partial escape
    memcpy(out + o, esc, n);
    o += n;
  }
  out[o] = '\0';
  return o;
}

void SerialProto::emitWifi(const char* ssid, const char* mode, const char* ip) {
  // Issue #159: the SSID is user-controlled (set_wifi / the joined network),
  // so it is escaped. essid holds up to 199 bytes of escaped SSID; with the
  // fixed parts (~43 B) and mode/ip (firmware-generated, <= 18 B) the line
  // always fits buf.
  char essid[200];
  jsonEscapeTo(essid, sizeof(essid), ssid ? ssid : "");
  char buf[288];
  snprintf(buf, sizeof(buf),
           "{\"type\":\"wifi\",\"ssid\":\"%s\",\"mode\":\"%s\",\"ip\":\"%s\"}",
           essid, mode ? mode : "sta", ip ? ip : "0.0.0.0");
  emit(buf);
}

// ---------------------------------------------------------------------------
// Minimal JSON field extractors
//
// These are intentionally tiny and dependency-free (no ArduinoJson).
// They handle the flat, single-line JSON objects used by this protocol:
//   {"cmd":"drive","speed":50,"steer":0}
// They do NOT handle nested objects, arrays, or escaped strings — none of
// which appear in the protocol. See issue #29 §3 for the message shapes.
// ---------------------------------------------------------------------------

// Locate the top-level key `key` in a flat, single-line JSON object.
//
// Issue #110: the extractors used to find the key with strstr(json, "\"key\""),
// which matches the key name *anywhere* in the line — including inside a
// quoted string value — so a malformed/foreign line could feed an unintended
// value into a command. The key is now located with a single left-to-right
// pass that skips over quoted string values (honoring backslash escapes), so
// a candidate key must be a real JSON object member: a quoted string that is
// immediately followed (after optional whitespace) by a ':'. A key name that
// merely appears inside a string value is never mistaken for the field.
//
// Returns a pointer to the opening quote of the key, or nullptr if the key
// is not a top-level member.
static const char* jsonFindKey(const char* json, const char* key) {
  if (!json || !key) return nullptr;
  size_t klen = strlen(key);
  if (klen == 0) return nullptr;

  const char* p = json;
  while (*p) {
    if (*p != '"') { p++; continue; }
    // p is a double quote. Scan to the matching closing quote, honoring
    // backslash escapes (\\ and \\\"), to read this string's content.
    const char* start = p + 1;
    const char* q = start;
    while (*q) {
      // Issue #159: a backslash escapes the next byte. If it is the last
      // byte of the line there is no escaped byte (q[1] is the NUL), so the
      // string is unterminated - stop instead of stepping past the NUL.
      if (*q == '\\') {
        if (q[1] == '\0') break;
        q += 2;
        continue;
      }
      if (*q == '"') break;
      q++;
    }
    if (*q != '"') break;   // unterminated string -> stop scanning
    size_t slen = (size_t)(q - start);
    if (slen == klen && memcmp(start, key, klen) == 0) {
      // Candidate key: it is a member only if a ':' follows (after any
      // whitespace). A string *value* (or garbage) is not followed by ':'.
      const char* r = q + 1;
      while (*r == ' ' || *r == '\t') r++;
      if (*r == ':') return p;
    }
    p = q + 1;   // skip past this string, keep scanning
  }
  return nullptr;
}

// After jsonFindKey() returned the key (at its opening quote), skip past
// "key" and the ':' (and any whitespace), leaving the pointer at the start
// of the value. Returns nullptr if the ':' is missing.
static const char* jsonValueStart(const char* keyPtr, size_t klen) {
  const char* p = keyPtr + klen + 2;   // past "key"
  while (*p == ' ' || *p == '\t') p++;
  if (*p != ':') return nullptr;
  p++;
  while (*p == ' ' || *p == '\t') p++;
  return p;
}

// Public wrapper (declared in serialproto.h) for the key locator, so the
// host tests can exercise it directly (issue #110).
const char* SerialProto::findTopLevelKey(const char* json, const char* key) {
  return jsonFindKey(json, key);
}

// Find "key" and copy the following string value into out.
bool SerialProto::jsonGetString(const char* json, const char* key,
                                char* out, size_t outSize) {
  if (!json || !key || !out || outSize == 0) return false;

  const char* k = jsonFindKey(json, key);
  if (!k) return false;
  const char* p = jsonValueStart(k, strlen(key));
  if (!p) return false;
  if (*p != '"') return false;   // must be a string value
  p++;

  size_t i = 0;
  while (*p && *p != '"' && i < outSize - 1) {
    if (*p == '\\' && *(p + 1)) { p++; }   // skip escape
    out[i++] = *p++;
  }
  out[i] = '\0';
  return (*p == '"');
}

// Find "key" and parse the following boolean value into *out.
bool SerialProto::jsonGetBool(const char* json, const char* key, bool* out) {
  if (!json || !key || !out) return false;

  const char* k = jsonFindKey(json, key);
  if (!k) return false;
  const char* p = jsonValueStart(k, strlen(key));
  if (!p) return false;

  if (strncmp(p, "true", 4) == 0)  { *out = true;  return true; }
  if (strncmp(p, "false", 5) == 0) { *out = false; return true; }
  return false;   // not a boolean literal
}

// Find "key" and parse the following integer value into *out (issue #159).
// Returns JSON_INT_ABSENT when the key is not a member, JSON_INT_INVALID when
// the key is present but its value is not a number or is outside the int
// range, and JSON_INT_OK otherwise. *out is only written on JSON_INT_OK.
SerialProto::JsonIntStatus SerialProto::jsonIntField(const char* json,
                                                     const char* key, int* out) {
  if (!json || !key || !out) return JSON_INT_ABSENT;

  const char* k = jsonFindKey(json, key);
  if (!k) return JSON_INT_ABSENT;
  const char* p = jsonValueStart(k, strlen(key));
  if (!p) return JSON_INT_ABSENT;

  bool neg = false;
  if (*p == '-') { neg = true; p++; }
  else if (*p == '+') { p++; }
  if (*p < '0' || *p > '9') return JSON_INT_INVALID;   // not a number
  // Accumulate the magnitude without overflow. The limit is the int range
  // (INT_MAX, or |INT_MIN| for a negative value), so the result is identical
  // on the 32-bit-long ESP8266 and on 64-bit-long hosts.
  const unsigned long limit = neg ? 2147483648UL : 2147483647UL;
  unsigned long mag = 0;
  while (*p >= '0' && *p <= '9') {
    unsigned long d = (unsigned long)(*p - '0');
    if (mag > (limit - d) / 10) return JSON_INT_INVALID;   // out of int range
    mag = mag * 10 + d;
    p++;
  }
  if (neg) *out = (mag == 2147483648UL) ? (-2147483647 - 1) : -(int)mag;
  else     *out = (int)mag;
  return JSON_INT_OK;
}
