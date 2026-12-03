// Host tests for the pre-reboot motor stop and the WebSocket drive guard
// (issue #153), against the REAL tankie.ino globals and handlers.
//
//   - serial reboot (SerialProto::loop): the motors are already 0 when the
//     3 s delay() begins, and stay 0 at ESP.restart()
//   - config-portal reboot (WiFiManager::handleConfigPost + loop): same
//     ordering, through the pre-reboot hook wired in tankie.ino's setup()
//   - WebSocket drive frame while a reboot is pending: ignored (no PWM change);
//     the same frame is applied once no reboot is pending (positive control)
//
// The ordering assertions use the shim's delay() snapshot (host_pwm_at_long_delay)
// and ESP.restart() snapshot (host_pwm_at_restart), see tests/test_main.cpp.
#include "test_main.h"
#include "config.h"
#include "config_serial.h"
#include "SparkFun_TB6612.h"
#include "tankdrive.h"
#include "serialproto.h"
#include "wifimanager.h"
#include <AsyncWebSocket.h>
#include <ESP8266WiFi.h>

#include <cstdint>
#include <cstring>
#include <string>

// tankie.ino globals (compiled into the same test binary).
extern TankDrive tank;
extern SerialProto serialProto;
extern WiFiManager wifiManager;
extern bool rebootInProgress;
extern int currentSpeed;
extern int currentSteer;
extern void stopMotorsBeforeReboot();
extern void handleWebSocketMessage(void *arg, uint8_t *data, size_t len);

// Same wiring tankie.ino's setup() does.
static void wireHooks() {
  serialProto.setPreRebootHook(stopMotorsBeforeReboot);
  wifiManager.setPreRebootHook(stopMotorsBeforeReboot);
}

static void resetState() {
  for (int i = 0; i < 64; i++) host_pin_level[i] = HIGH;
  for (int i = 0; i < 64; i++) host_pwm[i] = 0;
  host_restart_count = 0;
  host_long_delay_count = 0;
  rebootInProgress = false;
  currentSpeed = 0;
  currentSteer = 0;
  tank.setSpeed(0);
  tank.setSteer(0);
  host_set_millis(0);
  host_clear_serial_rx();
  Serial.clearCapture();
  wireHooks();
  serialProto.begin();   // clears any stale reboot-pending flag
  Serial.clearCapture();
}

static void expectMotorsStopped(const int* pwm) {
  CHECK_EQ_INT(pwm[PWMA], 0);
  CHECK_EQ_INT(pwm[PWMB], 0);
}

// Deliver a complete WS text frame the way the real library does.
static void sendWsText(const char* text) {
  AwsFrameInfo info;
  std::memset(&info, 0, sizeof(info));
  info.message_opcode = WS_TEXT;
  info.opcode = WS_TEXT;
  info.final = 1;
  info.len = (uint64_t)std::strlen(text);
  info.index = 0;
  handleWebSocketMessage(&info, (uint8_t *)text, std::strlen(text));
}

// ---------------------------------------------------------------------------
// Serial reboot: motors stopped before the delay and before the restart.
// ---------------------------------------------------------------------------
TEST(guard_serial_reboot_stops_motors_before_delay) {
  resetState();
  tank.setSpeed(180);
  tank.setSteer(30);
  CHECK(host_pwm[PWMA] != 0 || host_pwm[PWMB] != 0);   // motors were running
  serialProto.injectLine("{\"cmd\":\"reboot\"}");
  serialProto.loop();
  CHECK_EQ_INT(host_long_delay_count, 1);
  expectMotorsStopped(host_pwm_at_long_delay);
  CHECK_EQ_INT(host_restart_count, 1);
  expectMotorsStopped(host_pwm_at_restart);
  CHECK(rebootInProgress);                              // hook ran
  resetState();
}

// ---------------------------------------------------------------------------
// Config-portal reboot (WiFiManager): the hook runs before the delay.
// ---------------------------------------------------------------------------
TEST(guard_portal_reboot_stops_motors_before_delay) {
  resetState();
  tank.setSpeed(-100);
  AsyncWebServerRequest req;
  wifiManager.handleConfigPost(&req);                   // schedules the reboot
  wifiManager.loop();                                   // delay + restart
  CHECK_EQ_INT(host_long_delay_count, 1);
  expectMotorsStopped(host_pwm_at_long_delay);
  CHECK_EQ_INT(host_restart_count, 1);
  expectMotorsStopped(host_pwm_at_restart);
  CHECK(rebootInProgress);
  resetState();
}

// ---------------------------------------------------------------------------
// WebSocket drive while a reboot is pending: no motor change.
// ---------------------------------------------------------------------------
TEST(guard_ws_drive_ignored_while_reboot_pending) {
  resetState();
  stopMotorsBeforeReboot();                             // reboot now pending
  sendWsText("{\"cmd\":\"drive\",\"speed\":200,\"steer\":0}");
  expectMotorsStopped(host_pwm);
  CHECK_EQ_INT(currentSpeed, 0);
  CHECK(Serial.captured().find("drive: ignored, reboot pending") != std::string::npos);
  resetState();
}

// Positive control: the same frame moves the motors when no reboot is pending.
TEST(guard_ws_drive_applied_without_reboot) {
  resetState();
  sendWsText("{\"cmd\":\"drive\",\"speed\":200,\"steer\":0}");
  CHECK_EQ_INT(currentSpeed, 200);
  CHECK(host_pwm[PWMA] != 0 || host_pwm[PWMB] != 0);
  resetState();
}
