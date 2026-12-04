// Boot with a failed LittleFS mount (issue #145).
//
// setup() used to `return` as soon as LittleFS.begin() failed, so Wi-Fi,
// ElegantOTA and the HTTP server were never started and OTA (the recovery
// path) was unreachable. The fix keeps going: OTA and the server always
// start, only the LittleFS-backed routes are skipped, and "/" answers with a
// plain-text recovery notice that points at /update.
//
// These tests drive the REAL setup() from tankie.ino against the shims in
// tests/shims/ and assert on:
//   - LittleFS.begin() fails -> setup() still calls ElegantOTA.begin() and
//     starts the port-80 server, and fsMounted is false;
//   - the GET "/" handler then answers 503 text/plain mentioning /update;
//   - the config portal GET "/" (port 8080) answers 503 with a portal-specific
//     notice (Wi-Fi can still be saved via POST, which uses EEPROM);
//   - LittleFS.begin() succeeds -> fsMounted is true (the normal path).
#include "test_main.h"
#include <Arduino.h>
#include <ElegantOTA.h>
#include <ESPAsyncWebServer.h>
#include <LittleFS.h>
#include <EEPROM.h>

// Defined in tankie.ino (compiled into the test binary via run_tests.sh).
extern bool fsMounted;
void setup();

// Fresh-boot state for each test: no mount, no OTA/server starts recorded,
// no root handler, no recorded response.
static void resetBoot() {
  // Blank EEPROM: otherwise setup() -> connectSTA() spins forever on the
  // frozen host millis() if an earlier test left a stored SSID.
  host_eeprom_reset();
  host_littlefs_begin_ok = false;
  host_otaBeginCalls = 0;
  host_server80_begun = false;
  host_server80_rootGet = nullptr;
  host_server8080_rootGet = nullptr;
  host_lastSendCode = 0;
  host_lastSendBody = "";
}

// T1 - LittleFS fails: setup() does not abort; OTA and the server start.
TEST(littlefs_fail_setup_still_starts_ota_and_server) {
  resetBoot();
  setup();
  CHECK(!fsMounted);
  CHECK_EQ_INT(host_otaBeginCalls, 1);
  CHECK(host_server80_begun);
  CHECK(host_server80_rootGet != nullptr);
}

// T2 - LittleFS fails: GET "/" gives a 503 plain-text recovery message
// that names the /update OTA page (not the LittleFS index page).
TEST(littlefs_fail_root_serves_recovery_text) {
  resetBoot();
  setup();
  CHECK(host_server80_rootGet != nullptr);
  if (host_server80_rootGet != nullptr) {
    host_server80_rootGet(new AsyncWebServerRequest());
  }
  CHECK_EQ_INT(host_lastSendCode, 503);
  CHECK(host_lastSendBody.find("/update") != std::string::npos);
  CHECK(host_lastSendBody.find("LittleFS") != std::string::npos);
}

// T2b - LittleFS fails: the config portal's GET "/" (port 8080) explains
// that Wi-Fi can still be saved via POST, and names the AP-mode OTA URL.
TEST(littlefs_fail_portal_root_serves_portal_recovery_text) {
  resetBoot();
  setup();
  CHECK(host_server8080_rootGet != nullptr);
  if (host_server8080_rootGet != nullptr) {
    host_server8080_rootGet(new AsyncWebServerRequest());
  }
  CHECK_EQ_INT(host_lastSendCode, 503);
  CHECK(host_lastSendBody.find("Wi-Fi setup form") != std::string::npos);
  CHECK(host_lastSendBody.find("ssid") != std::string::npos);
  CHECK(host_lastSendBody.find("http://192.168.4.1/update") != std::string::npos);
}

// T3 - LittleFS mounts: normal path, fsMounted true, OTA still started once.
TEST(littlefs_ok_setup_marks_fs_mounted) {
  resetBoot();
  host_littlefs_begin_ok = true;
  setup();
  CHECK(fsMounted);
  CHECK_EQ_INT(host_otaBeginCalls, 1);
  CHECK(host_server80_begun);
  host_littlefs_begin_ok = false;
}
