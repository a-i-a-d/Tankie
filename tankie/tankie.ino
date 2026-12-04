// NOTE: This sketch uses the async web stack (AsyncWebServer).
// ElegantOTA must therefore be built in async mode. That is a per-library
// compile flag: build with -DELEGANTOTA_USE_ASYNC_WEBSERVER=1 (see README /
// arduino-cli --build-property "compiler.cpp.extra_flags=-DELEGANTOTA_USE_ASYNC_WEBSERVER=1").
// Control is serial-only (SerialProto). Port 80 serves the ElegantOTA page
// (HTTP Basic login, issue #201) and a tiny pointer page at "/"; the Wi-Fi
// config portal is on port 8080.
#include <ElegantOTA.h>
#include "tankdrive.h"
#include "config.h"
#include "batt.h"
#include "serialproto.h"
#include "wifimanager.h"
#include "netstate.h"
#include "wificfg.h"   // issue #201: OTA login in the EEPROM config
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
TankDrive tank(&M1, &M2);
Servo servoPan;
Servo servoTilt;

// WiFi configuration (STA with saved credentials, fallback config portal).
// See wifimanager.h/.cpp - replaces the WiFiManager library, which
// collides with ESPAsyncWebServer / ElegantOTA (see issue #21).
WiFiManager wifiManager;

// issue #145: false when LittleFS.begin() failed at boot. setup() keeps going
// (Wi-Fi, servos, ElegantOTA and the server all start) so OTA stays reachable
// for recovery; only the LittleFS-backed routes ("/" and the Wi-Fi portal form) are skipped.
bool fsMounted = false;

// Plain-text recovery message served at "/" instead of the LittleFS index page.
static const char FS_RECOVERY_MSG[] =
    "The Tankie filesystem (LittleFS) failed to mount, so the index page is unavailable.\n"
    "The control UI is on the Raspberry Pi: http://<pi>:8090/\n"
    "OTA is still running: open http://<tank-ip>/update (ElegantOTA, port 80) to flash a new image.\n"
    "If the tank is in config-AP mode (Wi-Fi \"tankie-esp\"), that is http://192.168.4.1/update.\n";

// Same for the config portal (port 8080): the Wi-Fi form is a LittleFS file,
// but the POST save goes to EEPROM, so Wi-Fi can still be configured.
static const char FS_RECOVERY_PORTAL_MSG[] =
    "The Tankie filesystem (LittleFS) failed to mount, so the Wi-Fi setup form is unavailable.\n"
    "Wi-Fi settings can still be saved by POSTing the form fields (ssid, pass, optional ip, gateway) to this page, e.g.:\n"
    "  curl -d ssid=MyWifi -d pass=secret http://192.168.4.1:8080/\n"
    "To restore the index page, flash a new filesystem image at http://<tank-ip>/update "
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

// Forward declarations: these helpers are defined later in the sketch but
// are called from setup()/loop() (the Arduino preprocessor concatenates the
// whole .ino before compiling, so the order is legal on the ESP; the host
// test build compiles the file as plain C++ and needs the declarations).
// The motor watchdog (stop after 1 s without a drive command) lives in
// SerialProto::checkWatchdog() (issue #163).
void setMotorsSafe();   // issue #44 C: safe motor state at the top of setup()
void notFound(AsyncWebServerRequest *request);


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

// OTA login (issue #201). The same credentials guard ElegantOTA (set with
// ElegantOTA.setAuth) and /ota/powersave. They come from the EEPROM config
// blob, or the defaults Tankie/Tankie when none are stored.
String otaUser;
String otaPass;

// Store and apply new OTA credentials. Called at boot (loadOtaAuth) and by
// the set_ota_auth serial command (SerialProto hook). ElegantOTA.setAuth()
// copies the values, and it is safe to call again while the server runs.
// Never log user or pass.
void applyOtaAuth(const char* user, const char* pass) {
  otaUser = user;
  otaPass = pass;
  ElegantOTA.setAuth(user, pass);
}

void loadOtaAuth() {
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  applyOtaAuth(user.c_str(), pass.c_str());
}

void otaPowersaveHandler(AsyncWebServerRequest *request) {
  if (!request->authenticate(otaUser.c_str(), otaPass.c_str())) {
    request->requestAuthentication();   // 401 + WWW-Authenticate (issue #201)
    return;
  }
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


// Issue #153: stop the motors before a deferred reboot (set_wifi / reboot /
// config-portal save). loop() does not run during the reboot delay, so the
// stop is applied here, immediately (TankDrive::setSpeed drives the H-bridge
// directly). Registered as the pre-reboot hook on WiFiManager and SerialProto.
void stopMotorsBeforeReboot() {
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
    Serial.println("[setup] LittleFS pages disabled (no filesystem); OTA still available at /update");
  }

  ElegantOTA.begin(&server);
  loadOtaAuth();   // issue #201: OTA login from EEPROM, or Tankie/Tankie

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
  serialProto.setOtaAuthHook(applyOtaAuth);   // issue #201: set_ota_auth
  wifiManager.begin(APSSID, APPSK);

  // Port 80 serves a tiny static pointer page at "/" (the control UI moved
  // to the Raspberry Pi). The WiFi setup form itself lives on the dedicated
  // config server below (port 8080).
  // Without the filesystem "/" answers with a plain-text recovery notice
  // (issue #145) instead.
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
  // index page or the ElegantOTA routes on port 80. The POST handler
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

  server.onNotFound(notFound);
  server.begin();
  configServer.begin();

}

void loop()
{
  serialProto.loop();   // NDJSON control link (issue #29); state + watchdog
  ElegantOTA.loop();
  wifiManager.loop();
  if (millis() - batTimer >= batInterval) {   // wrap-safe (issue #153)
    batTimer = millis();
    vin = batUpdate(R1, R2);   // the only ADC sampling outside setup() (issue #142)
    // send battery Value to server
    Serial.print("Battery Voltage: ");
    Serial.println(vin);
  }
}


void notFound(AsyncWebServerRequest *request) {
    request->send(404, "text/plain", "Not found");
}
