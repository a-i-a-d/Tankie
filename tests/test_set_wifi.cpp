// Host unit tests for the set_wifi / get_wifi / reboot serial commands
// (tankie/serialproto.cpp) - issue #56.
//
// The Pi (or a Pi-only agent) pushes the WiFi config over the serial NDJSON
// link; the ESP stores it in the reserved EEPROM sector (wificfg.h, issue
// #54 - the SAME path the config portal uses) and reboots to apply. These
// tests drive the REAL SerialProto against the REAL wificfg codec + the
// EEPROM shim (tests/shims/EEPROM.h, a 4 KB 0xFF-backed sector image) and
// assert:
//
//   - set_wifi (save) -> ack + the config actually landed in the EEPROM
//     sector (verified by reading it back with wifiCfgLoad) + reboot pending
//   - set_wifi (reset) -> the sector is wiped (wifiCfgLoad fails) + reboot
//   - malformed input (missing ssid, oversized ssid/pass, bad ip/gateway)
//     -> an error line + NO save + no reboot
//   - a full-cap (64-char ssid + 64-char pass) line is NOT truncated
//   - get_wifi -> returns ssid/mode/ip (no password), no reboot pending
//   - the reboot command -> ack + reboot pending
//   - the line reader still accepts a ~217-byte full-cap set_wifi line
//     (lineBuf_ was grown 128 -> 256, issue #56 Q4)
//
// On the host the ESP.restart() shim is a no-op, so the pending-reboot path
// never actually restarts the test process.
#include "test_main.h"
#include "config.h"
#include "config_serial.h"
#include "SparkFun_TB6612.h"
#include "tankdrive.h"
#include "serialproto.h"
#include "wificfg.h"
#include "netstate.h"
#include <EEPROM.h>
#include <ESP8266WiFi.h>   // issue #153: host_restart_count / host_pwm_at_restart

#include <cstdio>
#include <cstring>
#include <string>

// The two motors, exactly as tankie.ino wires them (shared STBY).
static Motor mLeft(AIN1, AIN2, PWMA, STBY);
static Motor mRight(BIN1, BIN2, PWMB, STBY);
static TankDrive tank(&mLeft, &mRight);
static Servo panServo;
static Servo tiltServo;

static float fakeBattery(float R1, float R2) { (void)R1; (void)R2; return 7.42f; }

static SerialProto proto(&tank, &panServo, &tiltServo, fakeBattery, 330000, 33000);

// Reset to a "fresh boot" state: blank EEPROM sector, clear capture, drop
// the hello line, and make sure no reboot is pending.
static void resetWifi() {
  host_eeprom_reset();
  netState.mode  = "";
  netState.ip    = "";
  netState.ssid  = "";
  panServo.reset();
  tiltServo.reset();
  for (int i = 0; i < 64; i++) host_pin_level[i] = HIGH;
  for (int i = 0; i < 64; i++) host_pwm[i] = 0;
  host_clear_serial_rx();
  Serial.clearCapture();
  host_set_millis(0);
  proto.begin();
  Serial.clearCapture();   // drop the hello line
  host_set_millis(0);
}

static bool capturedHasLine(const char* expected) {
  const std::string& cap = Serial.captured();
  return cap.find(std::string(expected) + "\n") != std::string::npos;
}
static bool capturedContains(const char* needle) {
  return Serial.captured().find(needle) != std::string::npos;
}

// ---------------------------------------------------------------------------
// T1 — set_wifi (save): ack + config landed in the EEPROM sector + reboot
// ---------------------------------------------------------------------------
TEST(set_wifi_save_lands_in_eeprom_and_reboots) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\","
                   "\"ip\":\"192.168.178.126\",\"gateway\":\"192.168.178.1\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK(proto.rebootPending());

  // The config must actually be in the EEPROM sector (the single source of
  // truth), readable back via the codec.
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "tankie-lan");
  CHECK(out.pass == "hunter2");
  CHECK(out.ip == "192.168.178.126");
  CHECK(out.gateway == "192.168.178.1");
}

TEST(set_wifi_dhcp_no_gateway) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\","
                   "\"ip\":\"dhcp\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK(proto.rebootPending());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "tankie-lan");
  CHECK(out.pass == "hunter2");
  CHECK(out.ip == "dhcp");
  CHECK(out.gateway.empty());
}

TEST(set_wifi_empty_ip_is_dhcp) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\"}");
  CHECK(proto.rebootPending());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "tankie-lan");
  CHECK(out.ip.empty());
}

// ---------------------------------------------------------------------------
// T2 — set_wifi (reset): sector wiped + reboot
// ---------------------------------------------------------------------------
TEST(set_wifi_reset_clears_wifi_and_reboots) {
  resetWifi();
  // Seed a config first, then reset it.
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\"}");
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));          // present
  CHECK(out.ssid == "tankie-lan");

  proto.injectLine("{\"cmd\":\"set_wifi\",\"reset\":true}");
  CHECK(proto.rebootPending());
  WifiCfg out2;
  CHECK(wifiCfgLoad(&out2));         // the blob stays (it holds the OTA login)...
  CHECK(out2.ssid.length() == 0);    // ...but the Wi-Fi fields are cleared
}

TEST(set_wifi_reset_on_blank_sector_still_acks) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"reset\":true}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK(proto.rebootPending());
}

// ---------------------------------------------------------------------------
// T3 — malformed input: error + NO save + no reboot
// ---------------------------------------------------------------------------
TEST(set_wifi_missing_ssid_is_error) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"pass\":\"hunter2\"}");
  CHECK(capturedContains("\"code\":\"missing\""));
  CHECK(capturedContains("\"field\":\"ssid\""));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));         // nothing saved
}

TEST(set_wifi_empty_ssid_is_error) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"\",\"pass\":\"hunter2\"}");
  CHECK(capturedContains("\"code\":\"missing\""));
  CHECK(capturedContains("\"field\":\"ssid\""));
  CHECK(!proto.rebootPending());
}

TEST(set_wifi_oversized_ssid_is_error) {
  resetWifi();
  // 65 chars: one over WIFICFG_MAX_SSID (64).
  char ssid65[WIFICFG_MAX_SSID + 2];
  memset(ssid65, 'a', WIFICFG_MAX_SSID + 1); ssid65[WIFICFG_MAX_SSID + 1] = '\0';
  char line[256];
  std::snprintf(line, sizeof(line), "{\"cmd\":\"set_wifi\",\"ssid\":\"%s\"}", ssid65);
  proto.injectLine(line);
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"ssid\""));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

TEST(set_wifi_oversized_pass_is_error) {
  resetWifi();
  char pass65[WIFICFG_MAX_PASS + 2];
  memset(pass65, 'b', WIFICFG_MAX_PASS + 1); pass65[WIFICFG_MAX_PASS + 1] = '\0';
  char line[256];
  std::snprintf(line, sizeof(line), "{\"cmd\":\"set_wifi\",\"ssid\":\"tankie\",\"pass\":\"%s\"}", pass65);
  proto.injectLine(line);
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"pass\""));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

TEST(set_wifi_bad_ip_is_error) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\",\"ip\":\"999.1.1.1\"}");
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"ip\""));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

TEST(set_wifi_bad_gateway_is_error) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\","
                   "\"ip\":\"192.168.1.10\",\"gateway\":\"not-an-ip\"}");
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"gateway\""));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

// ---------------------------------------------------------------------------
// T4 — full-cap line is NOT truncated (lineBuf_ 128 -> 256, issue #56 Q4)
// ---------------------------------------------------------------------------
TEST(set_wifi_full_cap_line_is_not_truncated) {
  resetWifi();
  char ssid64[WIFICFG_MAX_SSID + 1];
  char pass64[WIFICFG_MAX_PASS + 1];
  memset(ssid64, 'a', WIFICFG_MAX_SSID); ssid64[WIFICFG_MAX_SSID] = '\0';
  memset(pass64, 'b', WIFICFG_MAX_PASS); pass64[WIFICFG_MAX_PASS] = '\0';

  char line[320];
  std::snprintf(line, sizeof(line),
                "{\"cmd\":\"set_wifi\",\"ssid\":\"%s\",\"pass\":\"%s\"}", ssid64, pass64);
  // The line is ~217 bytes - it would have been truncated by the old 128-byte
  // buffer. It must be accepted and stored in full.
  CHECK(strlen(line) > 128);
  proto.injectLine(line);
  CHECK(proto.rebootPending());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 64);
  CHECK(out.pass.length() == 64);
}

// A full-cap line fed byte-by-byte through the REAL serial reader must also
// arrive intact (exercises readSerial() against the grown lineBuf_).
TEST(set_wifi_full_cap_line_via_serial_reader) {
  resetWifi();
  char ssid64[WIFICFG_MAX_SSID + 1];
  char pass64[WIFICFG_MAX_PASS + 1];
  memset(ssid64, 'c', WIFICFG_MAX_SSID); ssid64[WIFICFG_MAX_SSID] = '\0';
  memset(pass64, 'd', WIFICFG_MAX_PASS); pass64[WIFICFG_MAX_PASS] = '\0';

  char line[320];
  std::snprintf(line, sizeof(line),
                "{\"cmd\":\"set_wifi\",\"ssid\":\"%s\",\"pass\":\"%s\"}\n", ssid64, pass64);
  host_feed_serial(line);
  proto.loop();
  CHECK(proto.rebootPending());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 64);
  CHECK(out.pass.length() == 64);
}

// ---------------------------------------------------------------------------
// T5 — get_wifi: returns ssid/mode/ip (no password), no reboot pending
// ---------------------------------------------------------------------------
TEST(get_wifi_returns_ssid_mode_ip) {
  resetWifi();
  netState.mode  = "sta";
  netState.ip    = "192.168.178.126";
  netState.ssid  = "tankie-lan";
  proto.injectLine("{\"cmd\":\"get_wifi\"}");
  CHECK(capturedHasLine(
    "{\"type\":\"wifi\",\"ssid\":\"tankie-lan\",\"mode\":\"sta\",\"ip\":\"192.168.178.126\"}"));
  CHECK(!proto.rebootPending());
  // The response must NOT echo the password.
  CHECK(!capturedContains("hunter2"));
}

TEST(get_wifi_defaults_when_no_network) {
  resetWifi();   // netState blank
  proto.injectLine("{\"cmd\":\"get_wifi\"}");
  CHECK(capturedHasLine(
    "{\"type\":\"wifi\",\"ssid\":\"\",\"mode\":\"sta\",\"ip\":\"0.0.0.0\"}"));
  CHECK(!proto.rebootPending());
}

// ---------------------------------------------------------------------------
// T6 — reboot command: ack + reboot pending
// ---------------------------------------------------------------------------
TEST(reboot_command_sets_pending) {
  resetWifi();
  CHECK(!proto.rebootPending());
  proto.injectLine("{\"cmd\":\"reboot\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK(proto.rebootPending());
}

// Issue #153: the reboot path must stop the motors BEFORE the 3 s delay and
// the ESP.restart() (loop() does not run during the delay). The shim records
// the PWM outputs at the moment restart() is called.
TEST(reboot_stops_motors_before_restart) {
  resetWifi();
  host_restart_count = 0;
  host_long_delay_count = 0;
  tank.setSpeed(150);
  tank.setSteer(40);
  CHECK(host_pwm[PWMA] != 0 || host_pwm[PWMB] != 0);   // motors were running
  proto.injectLine("{\"cmd\":\"reboot\"}");
  proto.loop();                                        // delay + restart
  CHECK_EQ_INT(host_long_delay_count, 1);              // the 3 s pre-reboot wait
  CHECK_EQ_INT(host_pwm_at_long_delay[PWMA], 0);       // ...began with motors stopped
  CHECK_EQ_INT(host_pwm_at_long_delay[PWMB], 0);
  CHECK_EQ_INT(host_restart_count, 1);
  CHECK_EQ_INT(host_pwm_at_restart[PWMA], 0);
  CHECK_EQ_INT(host_pwm_at_restart[PWMB], 0);
  host_restart_count = 0;
  host_long_delay_count = 0;
}

// A set_wifi save also stops the motors before the reboot.
TEST(set_wifi_stops_motors_before_restart) {
  resetWifi();
  host_restart_count = 0;
  host_long_delay_count = 0;
  tank.setSpeed(-120);
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"home\",\"pass\":\"secret123\"}");
  CHECK(proto.rebootPending());
  proto.loop();
  CHECK_EQ_INT(host_long_delay_count, 1);
  CHECK_EQ_INT(host_pwm_at_long_delay[PWMA], 0);
  CHECK_EQ_INT(host_pwm_at_long_delay[PWMB], 0);
  CHECK_EQ_INT(host_restart_count, 1);
  CHECK_EQ_INT(host_pwm_at_restart[PWMA], 0);
  CHECK_EQ_INT(host_pwm_at_restart[PWMB], 0);
  host_restart_count = 0;
  host_long_delay_count = 0;
}

// A fresh begin() clears a stale reboot-pending flag (so a reboot that was
// "pending" but the test process kept running does not leak into the next
// test's state).
TEST(begin_clears_reboot_pending) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"reboot\"}");
  CHECK(proto.rebootPending());
  proto.begin();
  CHECK(!proto.rebootPending());
}

// ---------------------------------------------------------------------------
// set_ota_auth (issue #201): store the OTA login, apply it through the hook,
// ack it, never echo the password, never reboot.
// ---------------------------------------------------------------------------

static std::string g_otaHookUser;
static std::string g_otaHookPass;
static int g_otaHookCalls = 0;
static void recordOtaHook(const char* user, const char* pass) {
  g_otaHookUser = user;
  g_otaHookPass = pass;
  g_otaHookCalls++;
}

// Fresh state for the OTA tests: blank EEPROM, hook recording, no reboot.
static void resetOta() {
  resetWifi();
  proto.setOtaAuthHook(recordOtaHook);
  g_otaHookUser.clear();
  g_otaHookPass.clear();
  g_otaHookCalls = 0;
  host_restart_count = 0;
  host_long_delay_count = 0;
}

// T1 - valid set: ack with the id echoed, stored, hook applied, no reboot.
TEST(set_ota_auth_stores_and_applies) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"hunter22secret\",\"id\":9}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1,\"id\":9}"));
  CHECK_EQ_INT(g_otaHookCalls, 1);
  CHECK(g_otaHookUser == "alice");
  CHECK(g_otaHookPass == "hunter22secret");
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");
  CHECK(pass == "hunter22secret");
  // No reboot: the flag stays clear and the ESP is not restarted.
  CHECK(!proto.rebootPending());
  proto.loop();
  CHECK_EQ_INT(host_restart_count, 0);
  CHECK_EQ_INT(host_long_delay_count, 0);
}

// T2 - the password never appears in any line the ESP emits.
TEST(set_ota_auth_never_echoes_password) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"hunter22secret\"}");
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"abc\"}");                 // rejected
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice:x\","
                   "\"password\":\"hunter22secret\"}");      // rejected
  proto.loop();                                              // state line
  CHECK(!capturedContains("hunter22secret"));
  CHECK(!capturedContains("abc\""));
  CHECK(capturedContains("{\"type\":\"ack\",\"seq\":1}"));
}

// T3 - missing user / password -> missing error, nothing stored.
TEST(set_ota_auth_missing_fields_are_errors) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"password\":\"hunter22secret\"}");
  CHECK(capturedContains("\"code\":\"missing\""));
  CHECK(capturedContains("\"field\":\"user\""));
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\"}");
  CHECK(capturedContains("\"field\":\"password\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));   // nothing saved
}

// T4 - invalid values -> range error on the right field, nothing stored.
TEST(set_ota_auth_invalid_values_are_errors) {
  resetOta();
  // user with ':'
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"a:b\",\"password\":\"hunter22\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"user\""));
  // empty user
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"\",\"password\":\"hunter22\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"user\""));
  // password too short
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":\"abc\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  // password 65 chars: over the cap, must not be cut to 64 and accepted
  char pass65[OTA_MAX_PASS + 2];
  memset(pass65, 'p', OTA_MAX_PASS + 1); pass65[OTA_MAX_PASS + 1] = '\0';
  char line[256];
  std::snprintf(line, sizeof(line), "{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":\"%s\"}", pass65);
  proto.injectLine(line);
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  // user 33 chars
  char user33[OTA_MAX_USER + 2];
  memset(user33, 'u', OTA_MAX_USER + 1); user33[OTA_MAX_USER + 1] = '\0';
  std::snprintf(line, sizeof(line), "{\"cmd\":\"set_ota_auth\",\"user\":\"%s\",\"password\":\"hunter22\"}", user33);
  proto.injectLine(line);
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"user\""));
  // non-string password
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":1234}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
  CHECK(!proto.rebootPending());
}

// T5 - a Wi-Fi save keeps the OTA login, and an OTA save keeps the Wi-Fi.
TEST(set_ota_auth_and_set_wifi_keep_each_other) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\"}");
  CHECK(proto.rebootPending());
  proto.begin();                       // a reboot would clear this; emulate the next boot
  Serial.clearCapture();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":\"hunter22secret\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "tankie-lan");     // Wi-Fi kept
  CHECK(out.otaUser == "alice");
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"other-lan\",\"pass\":\"hunter3\"}");
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "other-lan");
  CHECK(out.otaUser == "alice");       // OTA login kept across the Wi-Fi save
  CHECK(out.otaPass == "hunter22secret");
}

// T6 - set_wifi reset (factory reset) also clears the OTA login.
TEST(set_wifi_reset_keeps_ota_login) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":\"hunter22secret\"}");
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"hunter2\"}");
  proto.injectLine("{\"cmd\":\"set_wifi\",\"reset\":true}");
  CHECK(proto.rebootPending());
  // Wi-Fi is gone, but the OTA login survives a reset (issue #201 review).
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 0);
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");
  CHECK(pass == "hunter22secret");
}

// T7 - the line from the real serial reader (the bridge's exact form).
TEST(set_ota_auth_via_serial_reader) {
  resetOta();
  host_feed_serial("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\",\"password\":\"hunter22secret\",\"id\":3}\n");
  proto.loop();
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1,\"id\":3}"));
  CHECK(!capturedContains("hunter22secret"));
  CHECK_EQ_INT(g_otaHookCalls, 1);
}

// ---------------------------------------------------------------------------
// set_ota_auth escapes and encoding (issue #201 review). jsonGetString() drops
// the backslash of any escape, so only \" and \\ may appear in the OTA fields.
// ---------------------------------------------------------------------------

// A \u escape would be stored as the text "u00e4": refuse it, store nothing.
TEST(set_ota_auth_rejects_unicode_escape) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"p\\u00e4ssword\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  CHECK(!capturedContains("\"type\":\"ack\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

// A \t escape would be stored as "t": refuse it, store nothing.
TEST(set_ota_auth_rejects_tab_escape) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"pass\\tword\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

// An escaped user is refused too (\u0069 would decode to "i").
TEST(set_ota_auth_rejects_escaped_user) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"al\\u0069ce\","
                   "\"password\":\"hunter22secret\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"user\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
}

// Raw (unescaped) non-ASCII bytes in the password are refused as well.
TEST(set_ota_auth_rejects_raw_non_ascii) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"p\xC3\xA4ssword\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"password\""));
  CHECK_EQ_INT(g_otaHookCalls, 0);
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));
}

// \" and \\ are the supported escapes: they decode to a quote and a backslash
// and are stored exactly (password a"b\c).
TEST(set_ota_auth_accepts_quote_and_backslash_escapes) {
  resetOta();
  proto.injectLine("{\"cmd\":\"set_ota_auth\",\"user\":\"alice\","
                   "\"password\":\"a\\\"b\\\\c\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK_EQ_INT(g_otaHookCalls, 1);
  CHECK(g_otaHookPass == "a\"b\\c");
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(pass == "a\"b\\c");
}

// ---------------------------------------------------------------------------
// Issue #178: set_wifi string fields use the same escape rule as set_ota_auth.
// jsonGetString() would store "\u00e4" as "u00e4", so it is refused; the bridge
// sends UTF-8 raw, which the firmware copies as is.
// ---------------------------------------------------------------------------
TEST(set_wifi_rejects_unicode_escape_in_ssid_and_pass) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie\\u00e4\",\"pass\":\"hunter2\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"ssid\""));
  CHECK(!capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  CHECK(!proto.rebootPending());
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));   // nothing stored

  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie-lan\",\"pass\":\"p\\u00e4ss\"}");
  CHECK(capturedContains("\"code\":\"range\",\"field\":\"pass\""));
  CHECK(!proto.rebootPending());
  CHECK(!wifiCfgLoad(&out));
}

TEST(set_wifi_accepts_raw_utf8_ssid) {
  resetWifi();
  // "Caf\xC3\xA9-LAN" as raw UTF-8 bytes (what the bridge sends).
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"Caf\xC3\xA9-LAN\",\"pass\":\"p\xC3\xA4ss\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "Caf\xC3\xA9-LAN");
  CHECK(out.pass == "p\xC3\xA4ss");
}

// \" and \\ decode to a quote and a backslash in set_wifi too.
TEST(set_wifi_accepts_quote_and_backslash_escapes) {
  resetWifi();
  proto.injectLine("{\"cmd\":\"set_wifi\",\"ssid\":\"tankie\",\"pass\":\"a\\\"b\\\\c\"}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.pass == "a\"b\\c");
}
