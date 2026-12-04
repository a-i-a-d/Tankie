// Host tests for the pre-reboot motor stop (issue #153), against the REAL
// tankie.ino hook and the real SerialProto / WiFiManager reboot paths.
//
//   - serial reboot (SerialProto::loop): the motors are already 0 when the
//     3 s delay() begins, and stay 0 at ESP.restart()
//   - config-portal reboot (WiFiManager::handleConfigPost + loop): same
//     ordering, through the pre-reboot hook wired in tankie.ino's setup()

// The ordering assertions use the shim's delay() snapshot (host_pwm_at_long_delay)
// and ESP.restart() snapshot (host_pwm_at_restart), see tests/test_main.cpp.
#include "test_main.h"
#include "config.h"
#include "config_serial.h"
#include "SparkFun_TB6612.h"
#include "tankdrive.h"
#include "serialproto.h"
#include "wifimanager.h"
#include <ESP8266WiFi.h>

#include <string>

// tankie.ino globals (compiled into the same test binary).
extern TankDrive tank;
extern SerialProto serialProto;
extern WiFiManager wifiManager;
extern void stopMotorsBeforeReboot();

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
  resetState();
}
