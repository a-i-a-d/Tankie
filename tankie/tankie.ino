// NOTE: This sketch uses the async web stack (AsyncWebServer / AsyncWebSocket).
// ElegantOTA must therefore be built in async mode. That is a per-library
// compile flag: build with -DELEGANTOTA_USE_ASYNC_WEBSERVER=1 (see README /
// arduino-cli --build-property "compiler.cpp.extra_flags=-DELEGANTOTA_USE_ASYNC_WEBSERVER=1").
#include <ElegantOTA.h>
#include "tankdrive.h"
#include "config.h"
#include "batt.h"
#include "serialproto.h"
#include "wifimanager.h"
#include "netstate.h"
#include "streaminfo.h"
#include <Servo.h>
#include <ESP8266WiFi.h>
#include <ESPAsyncTCP.h>
#include <ESPAsyncWebServer.h>
#include <FS.h>
#include "LittleFS.h"

Motor M2 = Motor(AIN1, AIN2, PWMA, STBY);
Motor M1 = Motor(BIN1, BIN2, PWMB, STBY);

AsyncWebServer server(80);
AsyncWebServer configServer(8080);
AsyncWebSocket ws("/ws");
TankDrive tank(&M1, &M2);
Servo servoPan;
Servo servoTilt;

// WiFi configuration (STA with saved credentials, fallback config portal).
// See wifimanager.h/.cpp - replaces the WiFiManager library, which
// collides with ESPAsyncWebServer / ElegantOTA (see issue #21).
WiFiManager wifiManager;

// issue #145: false when LittleFS.begin() failed at boot. setup() keeps going
// (Wi-Fi, servos, ElegantOTA and the server all start) so OTA stays reachable
// for recovery; only the LittleFS-backed web UI routes are skipped.
bool fsMounted = false;

// Plain-text recovery message served instead of the LittleFS web UI.
static const char FS_RECOVERY_MSG[] =
    "The Tankie filesystem (LittleFS) failed to mount, so the web UI is unavailable.\n"
    "OTA is still running: open http://<tank-ip>/update (ElegantOTA, port 80) to flash a new image.\n"
    "If the tank is in config-AP mode (Wi-Fi \"tankie-esp\"), that is http://192.168.4.1/update.\n";

// Same for the config portal (port 8080): the Wi-Fi form is a LittleFS file,
// but the POST save goes to EEPROM, so Wi-Fi can still be configured.
static const char FS_RECOVERY_PORTAL_MSG[] =
    "The Tankie filesystem (LittleFS) failed to mount, so the Wi-Fi setup form is unavailable.\n"
    "Wi-Fi settings can still be saved by POSTing the form fields (ssid, pass, optional ip, gateway) to this page, e.g.:\n"
    "  curl -d ssid=MyWifi -d pass=secret http://192.168.4.1:8080/\n"
    "To restore the web UI, flash a new filesystem image at http://<tank-ip>/update "
    "(http://192.168.4.1/update in config-AP mode).\n";


float vin = 0.0;
float R1 = 330000;
float R2 = 33000;

// Serial control protocol (issue #29) — the single hardened entry
// point for motor/servo commands over the USB-serial link.
// Reads the cached battery value (batt.cpp, issue #142) - never the ADC.
SerialProto serialProto(&tank, &servoPan, &servoTilt, batVoltageCached, R1, R2);
// Issue #153: unsigned so the wrap-safe `millis() - batTimer` difference is used.
unsigned long batInterval = 1000;
unsigned long batTimer = 0;

// Current state (updated by the websocket handler, broadcast to clients)
int currentSpeed = 0;
int currentSteer = 0;
int currentPan = 90;
int currentTilt = 90;
long lastCommandMs = 0;

// Safety watchdog: if no command arrives within this window the motors are
// stopped and the servos return to center, so a lost/disconnected client can
// never leave the tank driving unattended.
const unsigned long COMMAND_TIMEOUT_MS = 5000;
bool watchdogActive = false;

// Forward declarations: these helpers are defined later in the sketch but
// are called from setup()/loop() (the Arduino preprocessor concatenates the
// whole .ino before compiling, so the order is legal on the ESP; the host
// test build compiles the file as plain C++ and needs the declarations).
void setMotorsSafe();   // issue #44 C: safe motor state at the top of setup()
void broadcastState();
void broadcastWatchdog();
void notFound(AsyncWebServerRequest *request);
void eventHandler(AsyncWebSocket *server, AsyncWebSocketClient *client,
                  AwsEventType type, void *arg, uint8_t *data, size_t len);


// Force the TB6612FNG into a known, non-driving state before anything else
// runs, so a bad/strapping-pin boot can never leave the motors spinning at
// max speed (issue #44 C). STBY=LOW puts both H-bridges in standby and the
// direction + PWM pins LOW = no drive. drive() re-asserts STBY=HIGH on every
// command, so normal operation is unaffected.
void setMotorsSafe() {
  pinMode(STBY, OUTPUT);  digitalWrite(STBY, LOW);
  pinMode(PWMA, OUTPUT);  digitalWrite(PWMA, LOW);
  pinMode(AIN1, OUTPUT);  digitalWrite(AIN1, LOW);
  pinMode(AIN2, OUTPUT);  digitalWrite(AIN2, LOW);
  pinMode(PWMB, OUTPUT);  digitalWrite(PWMB, LOW);
  pinMode(BIN1, OUTPUT);  digitalWrite(BIN1, LOW);
  pinMode(BIN2, OUTPUT);  digitalWrite(BIN2, LOW);
}

// ---------------------------------------------------------------------------
// OTA power-save toggle (issue #133)
//
// In STA mode the ESP8266 WiFi stack runs with modem-sleep (power save) ON
// by default (core 3.1.2 default WIFI_MODEM_SLEEP). In that mode the radio
// periodically wakes to poll the (external) AP on the DTIM/beacon schedule.
// During the sustained ~2 MB flash erase+write of the LittleFS data
// partition that concurrent beacon-poll activity trips the interrupt
// watchdog and the chip RESETS mid-OTA at a random percent (issue #133).
// In AP mode the ESP *is* the AP - there is no external beacon-poll - which
// is exactly why the data partition never failed to flash there.
//
// This route lets a flasher (raspberry_pi/flash_ota.sh) disable modem-sleep
// for the duration of the data-partition upload and restore it afterwards
// (restoring keeps the idle draw low - the tank is battery-powered):
//
//   GET /ota/powersave?on=false   -> WiFi.setSleep(false)  (disable modem-sleep)
//   GET /ota/powersave?on=true    -> WiFi.setSleep(true)   (restore modem-sleep)
//
// Registered on the same server as the ElegantOTA /ota/* routes, BEFORE the
// LittleFS mount in setup(), so the OTA routes stay available even if the
// filesystem fails to mount. In AP mode the toggle is a harmless no-op.
// ---------------------------------------------------------------------------

// Mirror the core state for the host tests (tests/shims/ESP8266WiFi.h).
// true = modem-sleep currently disabled.
bool host_otaSleepDisabled = false;   // issue #133: defined here (single TU); extern in the shim header

void otaPowersaveHandler(AsyncWebServerRequest *request) {
  if (!request->hasParam("on")) {
    request->send(400, "text/plain", "missing ?on=true|false");
    return;
  }
  const String on = request->getParam("on")->value();
  bool ok;
  if (on == "false") {
    ok = WiFi.setSleep(false);   // disable modem-sleep (STA beacon-poll off)
  } else if (on == "true") {
    ok = WiFi.setSleep(true);    // restore modem-sleep
  } else {
    request->send(400, "text/plain", "bad ?on= value (use true|false)");
    return;
  }
  if (!ok) {
    request->send(500, "text/plain", "WiFi.setSleep failed");
    return;
  }
  host_otaSleepDisabled = (on == "false");
  request->send(200, "text/plain", (on == "false") ? "powersave off" : "powersave on");
}

// Register the OTA routes on the main server. Called at the top of setup()
// (before the LittleFS mount) so the OTA API is reachable even when the
// filesystem is missing/corrupt.
void registerOtaRoutes() {
  server.on("/ota/powersave", HTTP_GET, otaPowersaveHandler);
}


// Issue #153: set once a reboot is pending. While it is set the WebSocket
// drive command is ignored: SDK callbacks (AsyncWebSocket) still run during
// the reboot delay(), and a drive frame would re-energise the motors.
bool rebootInProgress = false;

// Issue #153: stop the motors before a deferred reboot (set_wifi / reboot /
// config-portal save). loop() does not run during the reboot delay, so the
// stop is applied here, immediately (TankDrive::setSpeed drives the H-bridge
// directly). Registered as the pre-reboot hook on WiFiManager and SerialProto.
void stopMotorsBeforeReboot() {
  rebootInProgress = true;
  currentSpeed = 0;
  currentSteer = 0;
  tank.setSpeed(0);
  tank.setSteer(0);
}

void setup() {
  setMotorsSafe();   // issue #44 C: first statement, before Serial/LittleFS/servos

  Serial.begin(SERIAL_PROTO_BAUD);  // 921600 8N1 — issue #29

  // issue #133: register the OTA power-save route BEFORE the LittleFS
  // mount, so the OTA API (and the modem-sleep toggle) stays available
  // even if the filesystem fails to mount.
  registerOtaRoutes();

  // issue #145: a failed mount must NOT abort setup(). Wi-Fi, servos,
  // ElegantOTA and the server still start so OTA can recover the device;
  // only the LittleFS-backed routes below are skipped.
  fsMounted = LittleFS.begin();
  if (!fsMounted) {
    Serial.println("An Error has occurred while mounting LittleFS");
    Serial.println("[setup] web UI disabled (no filesystem); OTA still available at /update");
  }

  ElegantOTA.begin(&server);

  ws.onEvent(eventHandler);
  server.addHandler(&ws);

  servoPan.attach(SERVO_PAN);
  servoTilt.attach(SERVO_TILT);
  servoPan.write(90);
  servoTilt.write(90);

  // Battery cache (issue #142): take the first reading before any state
  // message can be emitted, so the first state line has a valid voltage.
  batUpdate(R1, R2);

  // Serial control protocol: emit the hello handshake (issue #29).
  serialProto.begin();

  Serial.println();
  Serial.println();

  // WiFi: connect to the saved network (ssid.txt/pass.txt on LittleFS),
  // or open the "tankie-esp" config portal AP (http://192.168.4.1:8080)
  // when nothing is saved or the network is unreachable.
  wifiManager.setPreRebootHook(stopMotorsBeforeReboot);
  serialProto.setPreRebootHook(stopMotorsBeforeReboot);
  wifiManager.begin(APSSID, APPSK);

  // Port 80 always serves the tank control page (even in config mode, so the
  // page can hint at the portal URL). The WiFi setup form itself lives on
  // the dedicated config server below (port 8080).
  // Without the filesystem "/" answers with a plain-text recovery notice
  // (issue #145) instead of the web UI.
  server.on("/", HTTP_GET, [](AsyncWebServerRequest *request)
  {
    Serial.println("requested /");
    if (!fsMounted) {
      request->send(503, "text/plain", FS_RECOVERY_MSG);
      return;
    }
    request->send(LittleFS, "/index.html", String(), false);
  });

  // Config portal server (only meaningful while wifiManager.inConfigMode()):
  // the WiFi setup form on a dedicated port, so it never collides with the
  // tank control page or the ElegantOTA routes on port 80. The POST handler
  // stores Wi-Fi config in EEPROM, so it works without the filesystem.
  configServer.on("/", HTTP_GET, [](AsyncWebServerRequest *request)
  {
    Serial.println("config portal: requested /");
    if (!fsMounted) {
      request->send(503, "text/plain", FS_RECOVERY_PORTAL_MSG);
      return;
    }
    request->send(LittleFS, "/wifimanager.html", "text/html");
  });

  configServer.on("/", HTTP_POST, [](AsyncWebServerRequest *request)
  {
    wifiManager.handleConfigPost(request);
  });

  configServer.onNotFound(notFound);

  // Static web UI files live on LittleFS: only register them when it mounted.
  if (fsMounted) {
    server.on("/style.css", HTTP_GET, [](AsyncWebServerRequest *request){
      request->send(LittleFS, "/style.css", "text/css");
    });

    server.on("/joy.js", HTTP_GET, [](AsyncWebServerRequest *request){
      request->send(LittleFS, "/joy.js", "text/js");
    });

    server.on("/script.js", HTTP_GET, [](AsyncWebServerRequest *request){
      request->send(LittleFS, "/script.js", "text/js");
    });

    server.on("/tankie.png", HTTP_GET, [](AsyncWebServerRequest *request){
      request->send(LittleFS, "/tankie.png", "image/png");
    });
  }

  server.onNotFound(notFound);
  server.begin();
  configServer.begin();

}

void loop()
{
  serialProto.loop();   // NDJSON control link (issue #29)
  ElegantOTA.loop();
  wifiManager.loop();
  ws.cleanupClients();
  if (millis() - batTimer >= batInterval) {   // wrap-safe (issue #153)
    batTimer = millis();
    vin = batUpdate(R1, R2);   // the only ADC sampling outside setup() (issue #142)
    // send battery Value to server
    Serial.print("Battery Voltage: ");
    Serial.println(vin);
    // State feedback: battery + current speed/steer/pan/tilt, so a client
    // (e.g. the AI) always knows the actual tank state. Contract shape
    // (issue #32): {"type":"state","seq":N,"battery":...,"speed":...,...}.
    broadcastState();
  }

  // Safety watchdog: stop the motors and recenter the camera if no command
  // has been received for COMMAND_TIMEOUT_MS.
  if (watchdogActive && (millis() - lastCommandMs) > COMMAND_TIMEOUT_MS) {
    watchdogActive = false;
    Serial.println("Watchdog: no command received, stopping motors and centering camera");
    if (currentSpeed != 0 || currentSteer != 0) {
      currentSpeed = 0;
      currentSteer = 0;
      tank.setSpeed(0);
      tank.setSteer(0);
    }
    if (currentPan != 90 || currentTilt != 90) {
      currentPan = 90;
      currentTilt = 90;
      servoPan.write(90);
      servoTilt.write(90);
    }
    broadcastWatchdog();
  }
}


void notFound(AsyncWebServerRequest *request) {
    request->send(404, "text/plain", "Not found");
}

// ---------------------------------------------------------------------------
// WebSocket command handling (issue #32)
//
// The ESP /ws endpoint now speaks the JSON protocol contract (the same NDJSON
// shapes as the serial link, tankie/serialproto.h) instead of the legacy
// key=value dialect. The web UI (tankie/data/script.js) and the Pi bridge
// both send:
//   {"cmd":"drive","speed":N,"steer":M}
//   {"cmd":"pan","angle":N}
//   {"cmd":"tilt","angle":N}
//   {"cmd":"stop"}
// Non-JSON / unknown messages are logged and ignored (coexistence rule).
// Issue #159: a partial drive (only speed or only steer) sets the missing
// axis to 0 (unchanged behaviour, documented in docs/serial-protocol.md).
// A present but non-integer or out-of-int-range value rejects the command.
// ---------------------------------------------------------------------------

// Minimal JSON field extractors for the /ws fallback (dependency-free).
//
// Issue #110: the key is now located with SerialProto::findTopLevelKey() -
// the SAME string-aware, left-to-right key locator the serial NDJSON link
// uses (tankie/serialproto.cpp) - so a key name appearing inside a quoted
// string value is never mistaken for the field. Integer values are parsed by
// SerialProto::jsonIntField() (issue #159, shared with the serial link); only
// the string value parsing is local to this handler.
static const char* wsJsonKey(const char* json, const char* key) {
  const char* k = SerialProto::findTopLevelKey(json, key);
  if (!k) return nullptr;
  size_t klen = strlen(key);
  const char* p = k + klen + 2;   // past "key"
  while (*p == ' ' || *p == '\t') p++;
  if (*p != ':') return nullptr;
  p++;
  while (*p == ' ' || *p == '\t') p++;
  return p;
}

// Find "key" and copy the following string value (for the "cmd" dispatch).
static bool wsJsonGetString(const char* json, const char* key,
                            char* out, size_t outSize) {
  if (!json || !key || !out || outSize == 0) return false;
  const char* p = wsJsonKey(json, key);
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

// Apply a validated drive command (speed/steer) to the tank.
static void wsApplyDrive(int speed, int steer) {
  currentSpeed = speed;
  currentSteer = steer;
  tank.setSpeed(speed);
  tank.setSteer(steer);
  lastCommandMs = millis();
  watchdogActive = (speed != 0 || steer != 0);
}

// Apply a validated pan/tilt angle to the servo (clamped to 0-180).
static void wsApplyPan(int angle) {
  if (angle < 0) angle = 0;
  if (angle > 180) angle = 180;
  currentPan = angle;
  servoPan.write(angle);
  lastCommandMs = millis();
}

static void wsApplyTilt(int angle) {
  if (angle < 0) angle = 0;
  if (angle > 180) angle = 180;
  currentTilt = angle;
  servoTilt.write(angle);
  lastCommandMs = millis();
}

// Maximum size of a single WebSocket command message we accept (bytes).
// Equal to the serial line buffer SIZE (tankie/serialproto.h, lineBuf_[256]),
// but not to the serial content limit: a serial line holds at most 255 bytes
// (one byte of lineBuf_ is the NUL), while a WS message may be 256 bytes (the
// NUL-terminated copy below is WS_MSG_MAX + 1 bytes). Longer messages are
// REJECTED, not truncated: a cut-off command can still parse (e.g. a
// set_wifi missing its trailing ip/gateway), so it must never be run (#158).
// Also bounds stack use and avoids OOB writes.
static const size_t WS_MSG_MAX = 256;   // issue #56: a full-cap set_wifi line is ~217 B

void handleWebSocketMessage(void *arg, uint8_t *data, size_t len) {
  AwsFrameInfo *info = (AwsFrameInfo*)arg;
  // Only a complete, single-frame text message is parsed: final frame,
  // starting at index 0, and the frame carries the whole message (len ==
  // info->len). Fragmented or partial messages are ignored (no reassembly).
  if (info->final && info->index == 0 && info->len == len && info->opcode == WS_TEXT) {
    if (data != NULL) {
      // Reject over-long messages before parsing anything (issue #158).
      // The WS path has no error reply today (see the Serial.println logs
      // below), so log and drop.
      if (len > WS_MSG_MAX || info->len > WS_MSG_MAX) {
        Serial.print("Ignoring websocket message longer than ");
        Serial.print((unsigned long)WS_MSG_MAX);
        Serial.println(" bytes");
        return;
      }
      // Copy the frame into a bounded, NUL-terminated buffer and parse
      // THAT (issue #34). ESPAsyncWebSocket hands us a pointer into the
      // TCP receive pbuf with no NUL-terminator guarantee - it even
      // restores data[datalen] after the handler returns - so we must
      // not write past `len` and must not read `data` as a C string.
      char buf[WS_MSG_MAX + 1];
      memcpy(buf, data, len);
      buf[len] = '\0';
      const char* msg = buf;
      Serial.print("Data received: ");
      Serial.println(msg);

      // Only accept JSON objects (the protocol contract).
      if (msg[0] != '{') {
        Serial.println("Ignoring non-JSON websocket message");
        return;
      }

      char cmd[16];
      if (!wsJsonGetString(msg, "cmd", cmd, sizeof(cmd))) {
        Serial.println("Ignoring websocket message without a cmd field");
        return;
      }

      if (strcmp(cmd, "drive") == 0) {
        if (rebootInProgress) {   // issue #153: no motor moves during a reboot
          Serial.println("drive: ignored, reboot pending");
          return;
        }
        int speed = 0, steer = 0;
        SerialProto::JsonIntStatus sp = SerialProto::jsonIntField(msg, "speed", &speed);
        SerialProto::JsonIntStatus st = SerialProto::jsonIntField(msg, "steer", &steer);
        if (sp == SerialProto::JSON_INT_INVALID || st == SerialProto::JSON_INT_INVALID) {
          Serial.println("drive: speed/steer is not a valid integer");
          return;
        }
        if (sp == SerialProto::JSON_INT_ABSENT && st == SerialProto::JSON_INT_ABSENT) {
          Serial.println("drive: missing speed/steer");
          return;
        }
        if (speed < -255 || speed > 255 || steer < -255 || steer > 255) {
          Serial.println("drive: speed/steer out of range [-255, 255]");
          return;
        }
        wsApplyDrive(speed, steer);
      } else if (strcmp(cmd, "pan") == 0) {
        int angle = 0;
        SerialProto::JsonIntStatus s = SerialProto::jsonIntField(msg, "angle", &angle);
        if (s == SerialProto::JSON_INT_INVALID) {
          Serial.println("pan: angle is not a valid integer");
          return;
        }
        if (s == SerialProto::JSON_INT_ABSENT) {
          Serial.println("pan: missing angle");
          return;
        }
        if (angle < 0 || angle > 180) {
          Serial.println("pan: angle out of range [0, 180]");
          return;
        }
        wsApplyPan(angle);
      } else if (strcmp(cmd, "tilt") == 0) {
        int angle = 0;
        SerialProto::JsonIntStatus s = SerialProto::jsonIntField(msg, "angle", &angle);
        if (s == SerialProto::JSON_INT_INVALID) {
          Serial.println("tilt: angle is not a valid integer");
          return;
        }
        if (s == SerialProto::JSON_INT_ABSENT) {
          Serial.println("tilt: missing angle");
          return;
        }
        if (angle < 0 || angle > 180) {
          Serial.println("tilt: angle out of range [0, 180]");
          return;
        }
        wsApplyTilt(angle);
      } else if (strcmp(cmd, "stop") == 0) {
        wsApplyDrive(0, 0);
      } else {
        Serial.print("Unknown websocket cmd: ");
        Serial.println(cmd);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// State / watchdog broadcast (issue #32)
//
// The ESP now broadcasts the contract shapes so the web UI (and any other
// JSON client) can parse a single, well-defined message type:
//   {"type":"state","seq":N,"battery":B,"speed":S,"steer":T,"pan":P,"tilt":U}
//   {"type":"watchdog"}
// ---------------------------------------------------------------------------
static unsigned long wsSeq = 0;

void broadcastState() {
  float battery = batVoltageCached(R1, R2);   // cached, see loop() (issue #142)
  wsSeq++;
  // Issue #46: include the network mode + IP in the websocket state
  // broadcast so the web UI can display it without the boot console.
  const char* mode = "sta";
  const char* ip   = "0.0.0.0";
  if (netState.mode.length() > 0) mode = netState.mode.c_str();
  if (netState.ip.length() > 0)   ip   = netState.ip.c_str();

  // Issue #51: append the stream URL the Pi pushed via set_stream (if any).
  // The field is omitted until the Pi has provided one, so the line shape is
  // unchanged for firmware/bridge pairs that do not use it. buf is 256: a
  // realistic stream_url makes the full line 171 bytes (160 would truncate it
  // into invalid JSON).
  char buf[256];
  if (streamInfo.url.length() > 0) {
    snprintf(buf, sizeof(buf),
             "{\"type\":\"state\",\"seq\":%lu,\"battery\":%.2f,"
             "\"speed\":%d,\"steer\":%d,\"pan\":%d,\"tilt\":%d,"
             "\"net_mode\":\"%s\",\"net_ip\":\"%s\","
             "\"stream_url\":\"%s\"}",
             wsSeq, battery, currentSpeed, currentSteer, currentPan, currentTilt,
             mode, ip, streamInfo.url.c_str());
  } else {
    snprintf(buf, sizeof(buf),
             "{\"type\":\"state\",\"seq\":%lu,\"battery\":%.2f,"
             "\"speed\":%d,\"steer\":%d,\"pan\":%d,\"tilt\":%d,"
             "\"net_mode\":\"%s\",\"net_ip\":\"%s\"}",
             wsSeq, battery, currentSpeed, currentSteer, currentPan, currentTilt,
             mode, ip);
  }
  ws.textAll(buf);
}

void broadcastWatchdog() {
  ws.textAll("{\"type\":\"watchdog\"}");
}

void eventHandler(AsyncWebSocket *server, AsyncWebSocketClient *client, AwsEventType type, void *arg, uint8_t *data, size_t len) {
  switch (type) {
    case WS_EVT_CONNECT:
      Serial.printf("WebSocket client #%u connected from %s\n", client->id(), client->remoteIP().toString().c_str());
      break;
    case WS_EVT_DISCONNECT:
      Serial.printf("WebSocket client #%u disconnected\n", client->id());
      break;
    case WS_EVT_DATA:
      handleWebSocketMessage(arg, data, len);
      break;
    case WS_EVT_PONG:
    case WS_EVT_ERROR:
      break;
  }
}
