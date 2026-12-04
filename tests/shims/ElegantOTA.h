// Host-side shim for <ElegantOTA.h> (Tankie unit tests, issue #34).
//
// tankie.ino starts ElegantOTA in setup() (ElegantOTA.begin(&server)) and
// polls it in loop() (ElegantOTA.loop()). The host tests never call
// setup()/loop(), so this is a compile-only stub matching the real
// library's instance-based API (extern ElegantOTAClass ElegantOTA).
#pragma once

#include <Arduino.h>
#include <ESPAsyncWebServer.h>

// issue #145: counts begin() calls so the tests can assert that setup()
// still starts OTA when the LittleFS mount fails.
inline int host_otaBeginCalls = 0;
// issue #201: the login last given to ElegantOTA.setAuth().
inline std::string host_otaAuthUser;
inline std::string host_otaAuthPass;
inline int host_otaAuthSetCalls = 0;

class ElegantOTAClass {
 public:
  void begin(AsyncWebServer* server, const char* username = "",
             const char* password = "") { (void)server; (void)username; (void)password;
    host_otaBeginCalls++; }
  // issue #201: the login. Records the last values for the host tests.
  void setAuth(const char* username, const char* password) {
    host_otaAuthUser = username ? username : "";
    host_otaAuthPass = password ? password : "";
    host_otaAuthSetCalls++;
  }
  void clearAuth() { host_otaAuthUser = ""; host_otaAuthPass = ""; }
  void loop() {}
};

extern ElegantOTAClass ElegantOTA;
