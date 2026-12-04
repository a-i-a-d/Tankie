// Unit tests for the serial control protocol (tankie/serialproto.cpp) - issue #29.
//
// Covers the NDJSON command dispatch, validation + clamping, seq/ack
// correlation, the command watchdog (fire + re-arm), the hello handshake,
// the 1 Hz state broadcast, and the line reader (partial lines, CRLF,
// non-JSON garbage).
//
// The tests drive the REAL SerialProto class against the REAL TankDrive
// (real config.h motor pins) and a Servo shim, and assert on:
//   - the H-bridge PWM/direction pins (motors actually moved)
//   - the servo angle (pan/tilt actually moved)
//   - the Serial capture buffer (the exact NDJSON lines emitted)
//
// Time is deterministic: tests advance millis() via host_set_millis().
#include "test_main.h"
#include "config.h"
#include "config_serial.h"
#include "SparkFun_TB6612.h"
#include "tankdrive.h"
#include "serialproto.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include "netstate.h"

// The two motors, exactly as tankie.ino wires them (shared STBY).
static Motor mLeft(AIN1, AIN2, PWMA, STBY);
static Motor mRight(BIN1, BIN2, PWMB, STBY);
static TankDrive tank(&mLeft, &mRight);
static Servo panServo;
static Servo tiltServo;

// A battery reader that returns a fixed, known voltage so the state
// broadcast is deterministic (the real getBatVoltage() reads the ADC).
static float fakeBattery(float R1, float R2) { (void)R1; (void)R2; return 7.42f; }

static SerialProto proto(&tank, &panServo, &tiltServo, fakeBattery, 330000, 33000);

// Reset everything to a "fresh boot" state before each test.
static void resetProto() {
  panServo.reset();
  tiltServo.reset();
  for (int i = 0; i < 64; i++) host_pin_level[i] = HIGH;
  for (int i = 0; i < 64; i++) host_pwm[i] = 0;
  host_clear_serial_rx();
  Serial.clearCapture();
  host_set_millis(0);
  proto.begin();
  // begin() emits the hello line; drop it from the capture so tests can
  // assert on exactly the lines a command produces.
  Serial.clearCapture();
  host_set_millis(0);
}

// True if the capture contains a line that is exactly `expected`.
static bool capturedHasLine(const char* expected) {
  const std::string& cap = Serial.captured();
  const std::string want = std::string(expected) + "\n";
  return cap.find(want) != std::string::npos;
}

static bool capturedContains(const char* needle) {
  return Serial.captured().find(needle) != std::string::npos;
}

// ---------------------------------------------------------------------------
// T1 — hello handshake
// ---------------------------------------------------------------------------
TEST(hello_on_begin) {
  resetProto();
  Serial.clearCapture();
  proto.begin();
  char want[96];
  std::snprintf(want, sizeof(want),
                "{\"type\":\"hello\",\"proto\":%d,\"fw\":\"%s\"}",
                (int)SERIAL_PROTO_VERSION, TANKIE_FW_VERSION);
  CHECK(capturedHasLine(want));
}

TEST(hello_proto_version_is_two) {
  resetProto();
  Serial.clearCapture();
  proto.begin();
  CHECK(capturedHasLine("{\"type\":\"hello\",\"proto\":2,\"fw\":\"v0.1-serial\"}"));
  CHECK(SERIAL_PROTO_VERSION == 2);
}

// Issue #212: {"cmd":"hello"} re-sends the boot hello line, with the same
// format and proto, and does nothing else (no ack, no seq bump, no motion).
TEST(hello_command_resends_hello_with_proto_two) {
  resetProto();
  proto.injectLine("{\"cmd\":\"hello\"}");
  CHECK(capturedHasLine("{\"type\":\"hello\",\"proto\":2,\"fw\":\"v0.1-serial\"}"));
  CHECK_EQ_INT(Serial.captured().size(),
               std::string("{\"type\":\"hello\",\"proto\":2,\"fw\":\"v0.1-serial\"}\n").size());
}

TEST(hello_command_causes_no_motion_or_state_change) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":120,\"steer\":0}");
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":30}");
  Serial.clearCapture();
  const unsigned long seqBefore = proto.seq();
  const int speedBefore = proto.speed();
  const int steerBefore = proto.steer();
  const int panBefore = proto.pan();
  const int tiltBefore = proto.tilt();
  const int pwmBefore = host_pwm[PWMA];
  proto.injectLine("{\"cmd\":\"hello\"}");
  CHECK_EQ_INT(proto.seq(), seqBefore);          // no seq bump
  CHECK(proto.speed() == speedBefore);           // drive state unchanged
  CHECK(proto.steer() == steerBefore);
  CHECK(proto.pan() == panBefore);               // servos unchanged
  CHECK(proto.tilt() == tiltBefore);
  CHECK_EQ_INT(host_pwm[PWMA], pwmBefore);       // motors unchanged
  CHECK(!capturedContains("\"type\":\"ack\""));    // no ack
  CHECK(!capturedContains("\"type\":\"error\""));  // no error
}

// ---------------------------------------------------------------------------
// T2 — drive command: ack + seq + motors actually move
// ---------------------------------------------------------------------------
TEST(drive_straight_forward) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":0}");
  CHECK(proto.seq() == 1);
  CHECK(proto.speed() == 50);
  CHECK(proto.steer() == 0);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
  // steer 0 -> r_steer 0 -> both motors forward at 50.
  CHECK_EQ_INT(digitalRead(AIN1), HIGH);
  CHECK_EQ_INT(host_pwm[PWMA], 50);
  CHECK_EQ_INT(digitalRead(BIN1), HIGH);
  CHECK_EQ_INT(host_pwm[PWMB], 50);
}

TEST(drive_backward) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":-80,\"steer\":0}");
  CHECK(proto.speed() == -80);
  CHECK_EQ_INT(digitalRead(AIN1), LOW);   // reverse
  CHECK_EQ_INT(host_pwm[PWMA], 80);
}

TEST(drive_right_steer) {
  resetProto();
  // speed 100, steer +127 (issue #85: positive = right) -> r = 127*(100/127)=100 -> L=100, R=0
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":127}");
  CHECK(proto.steer() == 127);
  CHECK_EQ_INT(host_pwm[PWMA], 100);  // left motor at full
  CHECK_EQ_INT(host_pwm[PWMB], 0);    // right motor stopped (full right)
}

TEST(drive_acks_increment_seq) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":10,\"steer\":0}");
  CHECK(proto.seq() == 1);
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":20,\"steer\":0}");
  CHECK(proto.seq() == 2);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":2}"));
}

// ---------------------------------------------------------------------------
// T3 — pan / tilt: servo moves + state reflects it
// ---------------------------------------------------------------------------
TEST(pan_moves_servo) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":90}");
  CHECK(proto.pan() == 90);
  CHECK_EQ_INT(panServo.read(), 90);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
}

TEST(tilt_moves_servo) {
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":30}");
  CHECK(proto.tilt() == 30);
  CHECK_EQ_INT(tiltServo.read(), 30);
}

TEST(pan_zero_and_180_are_valid) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":0}");
  CHECK_EQ_INT(panServo.read(), 0);
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":180}");
  CHECK_EQ_INT(panServo.read(), 180);
}

// ---------------------------------------------------------------------------
// T4 — stop: motors off immediately, state.speed = 0
// ---------------------------------------------------------------------------
TEST(stop_turns_motors_off) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":120,\"steer\":0}");
  CHECK_EQ_INT(host_pwm[PWMA], 120);
  proto.injectLine("{\"cmd\":\"stop\"}");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 0);
  CHECK_EQ_INT(host_pwm[PWMA], 0);
  CHECK_EQ_INT(host_pwm[PWMB], 0);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":2}"));
}

// ---------------------------------------------------------------------------
// T5 — out-of-range -> error + NO state change
// ---------------------------------------------------------------------------
TEST(drive_speed_999_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":999,\"steer\":0}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
  CHECK(proto.speed() == 0);          // no state change
  CHECK_EQ_INT(host_pwm[PWMA], 0);    // motors untouched
}

TEST(drive_steer_999_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":999}");
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"steer\""));
  CHECK(proto.speed() == 0);
}

TEST(pan_181_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":181}");
  CHECK(capturedContains("\"field\":\"pan\""));
  CHECK_EQ_INT(panServo.read(), 0);   // servo untouched (shim default)
}

TEST(tilt_negative_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":-1}");
  CHECK(capturedContains("\"field\":\"tilt\""));
}

TEST(drive_boundary_values_are_accepted) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":255,\"steer\":255}");
  CHECK(proto.speed() == 255);
  CHECK(proto.steer() == 255);
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":-255,\"steer\":-255}");
  CHECK(proto.speed() == -255);
  CHECK(proto.steer() == -255);
}

// ---------------------------------------------------------------------------
// T6 — watchdog: fires after SERIAL_WATCHDOG_MS, re-arms on next command
// ---------------------------------------------------------------------------
TEST(watchdog_fires_after_timeout) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  CHECK_EQ_INT(host_pwm[PWMA], 100);
  CHECK(!proto.watchdogFired());

  host_set_millis(SERIAL_WATCHDOG_MS + 1);   // just past the timeout
  proto.loop();

  CHECK(proto.watchdogFired());
  CHECK(proto.speed() == 0);
  CHECK_EQ_INT(host_pwm[PWMA], 0);           // motors stopped
  CHECK_EQ_INT(host_pwm[PWMB], 0);
  CHECK(capturedHasLine("{\"type\":\"watchdog\"}"));
}

TEST(watchdog_does_not_fire_before_timeout) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  host_set_millis(SERIAL_WATCHDOG_MS);       // exactly at the timeout (not past)
  proto.loop();
  CHECK(!proto.watchdogFired());
  CHECK_EQ_INT(host_pwm[PWMA], 100);
}

TEST(watchdog_rearms_on_next_command) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  host_set_millis(SERIAL_WATCHDOG_MS + 1);
  proto.loop();
  CHECK(proto.watchdogFired());
  CHECK(capturedHasLine("{\"type\":\"watchdog\"}"));

  // A new command re-arms the watchdog and the motors run again.
  Serial.clearCapture();
  host_set_millis(SERIAL_WATCHDOG_MS + 2);
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":60,\"steer\":0}");
  CHECK(!proto.watchdogFired());
  CHECK_EQ_INT(host_pwm[PWMA], 60);

  // And it fires again after the next timeout.
  host_set_millis(2 * SERIAL_WATCHDOG_MS + 3);
  proto.loop();
  CHECK(proto.watchdogFired());
}

TEST(stop_rearms_watchdog) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  host_set_millis(SERIAL_WATCHDOG_MS + 1);
  proto.loop();
  CHECK(proto.watchdogFired());

  // stop re-arms: no new watchdog event immediately after.
  Serial.clearCapture();
  host_set_millis(SERIAL_WATCHDOG_MS + 2);
  proto.injectLine("{\"cmd\":\"stop\"}");
  CHECK(!proto.watchdogFired());
  CHECK(!capturedContains("\"type\":\"watchdog\""));
}

// Number of {"type":"watchdog"} lines in the capture (issue #163).
static int capturedWatchdogCount() {
  const std::string& cap = Serial.captured();
  const std::string needle = "{\"type\":\"watchdog\"}\n";
  int n = 0;
  for (size_t pos = cap.find(needle); pos != std::string::npos;
       pos = cap.find(needle, pos + needle.size())) {
    n++;
  }
  return n;
}

// ---------------------------------------------------------------------------
// Issue #163 — no watchdog event while the tank is stopped
// ---------------------------------------------------------------------------
TEST(stop_then_silence_emits_no_watchdog) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  proto.injectLine("{\"cmd\":\"stop\"}");
  Serial.clearCapture();
  host_set_millis(SERIAL_WATCHDOG_MS * 3);   // well past the timeout
  proto.loop();
  CHECK(!proto.watchdogFired());
  CHECK_EQ_INT(capturedWatchdogCount(), 0);
}

TEST(drive_zero_then_silence_emits_no_watchdog) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":50}");
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":0,\"steer\":0}");
  Serial.clearCapture();
  host_set_millis(SERIAL_WATCHDOG_MS * 3);
  proto.loop();
  CHECK(!proto.watchdogFired());
  CHECK_EQ_INT(capturedWatchdogCount(), 0);
}

TEST(moving_then_silence_fires_watchdog_once) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":100,\"steer\":0}");
  Serial.clearCapture();
  host_set_millis(SERIAL_WATCHDOG_MS + 1);
  proto.loop();
  CHECK(proto.watchdogFired());
  CHECK(proto.speed() == 0);
  CHECK_EQ_INT(host_pwm[PWMA], 0);
  CHECK_EQ_INT(capturedWatchdogCount(), 1);

  // No repeat event on later loops while the link stays silent.
  host_set_millis(SERIAL_WATCHDOG_MS * 4);
  proto.loop();
  proto.loop();
  CHECK_EQ_INT(capturedWatchdogCount(), 1);
}

TEST(moving_on_steer_only_then_silence_fires_watchdog) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":0,\"steer\":80}");
  host_set_millis(SERIAL_WATCHDOG_MS + 1);
  proto.loop();
  CHECK(proto.watchdogFired());
  CHECK(proto.steer() == 0);
}

// ---------------------------------------------------------------------------
// T7 — non-JSON garbage is ignored, link stays up
// ---------------------------------------------------------------------------
TEST(garbage_lines_are_ignored) {
  resetProto();
  proto.injectLine("Battery Voltage: 7.42");
  proto.injectLine("this is not json at all");
  proto.injectLine("");
  CHECK(proto.seq() == 0);
  CHECK(!capturedContains("\"type\":\"ack\""));
  CHECK(!capturedContains("\"type\":\"error\""));
  // The link is still alive: a valid command is still processed.
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":10,\"steer\":0}");
  CHECK(proto.seq() == 1);
}

TEST(unknown_cmd_is_ignored) {
  resetProto();
  proto.injectLine("{\"cmd\":\"fly\",\"speed\":50}");
  CHECK(proto.seq() == 0);
  CHECK(proto.speed() == 0);
}

// set_stream was removed with the stream push (issue #200, proto 2). The line
// now takes the unknown-command path: no ack, no error, no state change, and
// the state line never carries stream_url.
TEST(set_stream_now_goes_down_unknown_cmd_path) {
  resetProto();
  proto.injectLine("{\"cmd\":\"set_stream\",\"ip\":\"192.168.1.42\",\"port\":8889,\"path\":\"/cam/\"}");
  CHECK(proto.seq() == 0);
  CHECK(!capturedContains("\"type\":\"ack\""));
  CHECK(!capturedContains("\"type\":\"error\""));
  // The next periodic state line is unchanged: no stream_url field.
  host_set_millis(1000);
  proto.loop();
  CHECK(capturedContains("\"type\":\"state\""));
  CHECK(!capturedContains("stream_url"));
}

// ---------------------------------------------------------------------------
// Line reader: partial lines, CRLF, multi-line
// ---------------------------------------------------------------------------
TEST(line_reader_handles_partial_lines) {
  resetProto();
  // Feed a line in two chunks (simulates serial byte-by-byte arrival).
  host_feed_serial("{\"cmd\":\"drive\",\"speed\":4");
  proto.loop();
  CHECK(proto.seq() == 0);   // not a complete line yet
  host_feed_serial("0,\"steer\":0}\n");
  proto.loop();
  CHECK(proto.seq() == 1);
  CHECK(proto.speed() == 40);
}

TEST(line_reader_handles_crlf) {
  resetProto();
  host_feed_serial("{\"cmd\":\"pan\",\"angle\":45}\r\n");
  proto.loop();
  CHECK(proto.pan() == 45);
}

TEST(line_reader_handles_multiple_lines) {
  resetProto();
  host_feed_serial("{\"cmd\":\"pan\",\"angle\":10}\n{\"cmd\":\"tilt\",\"angle\":20}\n");
  proto.loop();
  CHECK(proto.pan() == 10);
  CHECK(proto.tilt() == 20);
  CHECK(proto.seq() == 2);
}

// ---------------------------------------------------------------------------
// State broadcast
// ---------------------------------------------------------------------------
TEST(state_broadcast_on_change) {
  resetProto();
  Serial.clearCapture();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":0}");
  // Issue #46: the state line now carries net_mode + net_ip (defaults
  // before WiFiManager has run: "sta" / "0.0.0.0").
  CHECK(capturedHasLine(
    "{\"type\":\"state\",\"seq\":1,\"battery\":7.42,\"speed\":50,\"steer\":0,\"pan\":90,\"tilt\":90,\"net_mode\":\"sta\",\"net_ip\":\"0.0.0.0\"}"));
}

TEST(state_broadcast_at_1hz) {
  resetProto();
  Serial.clearCapture();
  host_set_millis(0);
  proto.loop();   // t=0, no broadcast (just started)
  CHECK(!capturedContains("\"type\":\"state\""));
  host_set_millis(1000);
  proto.loop();   // t=1000 -> broadcast
  CHECK(capturedContains("\"type\":\"state\""));
  CHECK(capturedContains("\"battery\":7.42"));
}

// ---------------------------------------------------------------------------
// JSON extractor edge cases
// ---------------------------------------------------------------------------
TEST(json_int_handles_negative) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":-50,\"steer\":0}");
  CHECK(proto.speed() == -50);
}

TEST(json_int_handles_whitespace) {
  resetProto();
  proto.injectLine("{ \"cmd\" : \"drive\" , \"speed\" : 33 , \"steer\" : 0 }");
  CHECK(proto.speed() == 33);
}

// ===========================================================================
// Issue #31 — pan/tilt improvements: pan-rel, tilt-rel, center, sweep
// ===========================================================================

// ---------------------------------------------------------------------------
// T8 — pan-rel: relative from current, clamped to 0..180
// ---------------------------------------------------------------------------
TEST(pan_rel_moves_from_current) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":90}");
  CHECK_EQ_INT(panServo.read(), 90);
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":+20}");
  CHECK_EQ_INT(panServo.read(), 110);
  CHECK_EQ_INT(proto.pan(), 110);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":2}"));
}

TEST(pan_rel_negative_delta) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":90}");
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":-30}");
  CHECK_EQ_INT(panServo.read(), 60);
}

TEST(pan_rel_clamps_at_zero) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":10}");
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":-50}");
  CHECK_EQ_INT(panServo.read(), 0);   // clamped, no underflow
  CHECK_EQ_INT(proto.pan(), 0);
}

TEST(pan_rel_clamps_at_180) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":170}");
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":+50}");
  CHECK_EQ_INT(panServo.read(), 180); // clamped, no overflow
  CHECK_EQ_INT(proto.pan(), 180);
}

TEST(pan_rel_delta_out_of_range_is_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":+200}");
  CHECK(capturedContains("\"code\":\"range\""));
  CHECK(capturedContains("\"field\":\"delta\""));
  CHECK_EQ_INT(panServo.read(), 0);   // servo untouched
}

// ---------------------------------------------------------------------------
// T9 — tilt-rel: relative from current, clamped to 0..180
// ---------------------------------------------------------------------------
TEST(tilt_rel_moves_from_current) {
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":90}");
  proto.injectLine("{\"cmd\":\"tilt-rel\",\"delta\":-10}");
  CHECK_EQ_INT(tiltServo.read(), 80);
  CHECK_EQ_INT(proto.tilt(), 80);
}

TEST(tilt_rel_clamps_at_boundaries) {
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":5}");
  proto.injectLine("{\"cmd\":\"tilt-rel\",\"delta\":-50}");
  CHECK_EQ_INT(tiltServo.read(), 0);
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":175}");
  proto.injectLine("{\"cmd\":\"tilt-rel\",\"delta\":+50}");
  CHECK_EQ_INT(tiltServo.read(), 180);
}

// ---------------------------------------------------------------------------
// T10 — center: pan=90 AND tilt=90 in one ack
// ---------------------------------------------------------------------------
TEST(center_sets_both_servos) {
  resetProto();
  // Move both off-center first.
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":20}");
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":160}");
  CHECK_EQ_INT(panServo.read(), 20);
  CHECK_EQ_INT(tiltServo.read(), 160);
  // Center in a single command -> one ack.
  Serial.clearCapture();
  proto.injectLine("{\"cmd\":\"center\"}");
  CHECK_EQ_INT(panServo.read(), 90);
  CHECK_EQ_INT(tiltServo.read(), 90);
  CHECK_EQ_INT(proto.pan(), 90);
  CHECK_EQ_INT(proto.tilt(), 90);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":3}"));
  CHECK(capturedHasLine(
    "{\"type\":\"state\",\"seq\":3,\"battery\":7.42,\"speed\":0,\"steer\":0,\"pan\":90,\"tilt\":90,"
    "\"net_mode\":\"sta\",\"net_ip\":\"0.0.0.0\"}"));
}

// ---------------------------------------------------------------------------
// T11 — sweep: step-by-step, completion line, stop-cancels
// ---------------------------------------------------------------------------

TEST(sweep_pan_steps_and_completes) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":4}");
  CHECK(proto.sweepActive());
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));

  // 4 steps @ (2000/4)=500 ms each. The first position (from=0) applies on
  // the first loop(); the rest are spread over ~2 s. Positions: 0,45,90,135
  // (from + (to-from)*idx/steps). The 4th step (idx=3) is the last -> done.
  host_set_millis(500);  proto.loop();
  CHECK_EQ_INT(panServo.read(), 0);
  CHECK(proto.sweepActive());
  host_set_millis(1000); proto.loop();
  CHECK_EQ_INT(panServo.read(), 45);
  CHECK(proto.sweepActive());
  host_set_millis(1500); proto.loop();
  CHECK_EQ_INT(panServo.read(), 90);
  CHECK(proto.sweepActive());
  host_set_millis(2000); proto.loop();
  CHECK_EQ_INT(panServo.read(), 135);
  CHECK(!proto.sweepActive());   // 4th step applied -> sweep complete
  CHECK(capturedHasLine("{\"type\":\"sweep\",\"axis\":\"pan\",\"done\":true}"));
}

TEST(sweep_tilt_axis_uses_tilt_servo) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"tilt\",\"from\":180,\"to\":0,\"steps\":2}");
  CHECK(proto.sweepActive());
  host_set_millis(1000); proto.loop();  // step 0: 180 + (0-180)*0/2 = 180
  CHECK_EQ_INT(tiltServo.read(), 180);
  CHECK_EQ_INT(panServo.read(), 0);    // pan untouched (shim default)
  CHECK(proto.sweepActive());
  host_set_millis(2000); proto.loop(); // step 1: 180 + (0-180)*1/2 = 90 (last)
  CHECK_EQ_INT(tiltServo.read(), 90);
  CHECK(!proto.sweepActive());
  CHECK(capturedHasLine("{\"type\":\"sweep\",\"axis\":\"tilt\",\"done\":true}"));
}

TEST(sweep_stop_cancels_before_completion) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":10}");
  CHECK(proto.sweepActive());
  host_set_millis(200); proto.loop();   // apply a couple of steps
  // Cancel with stop.
  proto.injectLine("{\"cmd\":\"stop\"}");
  CHECK(!proto.sweepActive());
  // No completion line should have been emitted.
  CHECK(!capturedContains("\"done\":true"));
  // The servo stays where stop left it (not forced to the sweep end).
  int pos = panServo.read();
  CHECK(pos >= 0 && pos <= 180);
}

TEST(sweep_explicit_pan_cancels) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":10}");
  CHECK(proto.sweepActive());
  host_set_millis(200); proto.loop();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":45}");
  CHECK(!proto.sweepActive());
  CHECK_EQ_INT(panServo.read(), 45);
  CHECK(!capturedContains("\"done\":true"));
}

TEST(sweep_steps_out_of_range_is_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":0}");
  CHECK(capturedContains("\"field\":\"steps\""));
  CHECK(!proto.sweepActive());
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":51}");
  CHECK(capturedContains("\"field\":\"steps\""));
  CHECK(!proto.sweepActive());
}

TEST(sweep_bad_axis_is_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"yaw\",\"from\":0,\"to\":180,\"steps\":5}");
  CHECK(capturedContains("\"field\":\"axis\""));
  CHECK(!proto.sweepActive());
}

TEST(sweep_missing_fields_are_errors) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"to\":180,\"steps\":5}");
  CHECK(capturedContains("\"field\":\"from\""));
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"steps\":5}");
  CHECK(capturedContains("\"field\":\"to\""));
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180}");
  CHECK(capturedContains("\"field\":\"steps\""));
  CHECK(!proto.sweepActive());
}

TEST(sweep_out_of_range_endpoints_are_errors) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":-1,\"to\":180,\"steps\":5}");
  CHECK(capturedContains("\"field\":\"from\""));
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":181,\"steps\":5}");
  CHECK(capturedContains("\"field\":\"to\""));
  CHECK(!proto.sweepActive());
}

// ---------------------------------------------------------------------------
// Issue #110 — the JSON extractors must not match a key name that appears
// INSIDE a quoted string value (the old strstr scan did).
//
// The clean trigger: a string value that contains the byte sequence
// "speed" followed by ": 55". The old extractor matched the "speed" inside
// the note FIRST and drove at 55 (or range-errored on 999) instead of the
// real speed of 10. The key must only be matched as a top-level object
// member, never inside a string value.
// ---------------------------------------------------------------------------

TEST(issue110_key_name_inside_string_value_is_not_the_field) {
  // The issue's literal example: the key name appears inside the note string
  // value. It must not be mistaken for the "speed" field.
  resetProto();
  proto.injectLine("{\"note\":\"speed: 999\",\"cmd\":\"drive\",\"speed\":10}");
  CHECK(proto.speed() == 10);
  CHECK(proto.steer() == 0);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
}

TEST(issue110_embedded_key_with_in_range_value_drives_real_value) {
  // The note string value contains "speed" + ": 55" (an IN-RANGE value).
  // Old strstr extractor: drives at 55. Fixed: drives at the real 10.
  resetProto();
  proto.injectLine("{\"note\":\"x\"speed\": 55\",\"cmd\":\"drive\",\"speed\":10}");
  CHECK(proto.speed() == 10);
  CHECK(proto.steer() == 0);
}

TEST(issue110_embedded_key_with_out_of_range_value_still_drives_real_value) {
  // The note string value contains "speed" + ": 999" (OUT of range).
  // Old extractor: range-error -> speed 0. Fixed: drives at the real 10.
  resetProto();
  proto.injectLine("{\"note\":\"x\"speed\": 999\",\"cmd\":\"drive\",\"speed\":10}");
  CHECK(proto.speed() == 10);
}

TEST(issue110_embedded_steer_key_uses_real_steer) {
  // The note string value contains "steer" + ": 200" (in range).
  // Old extractor: steer 200. Fixed: steer 0 (the real value).
  resetProto();
  proto.injectLine("{\"note\":\"x\"steer\": 200\",\"cmd\":\"drive\",\"speed\":10,\"steer\":0}");
  CHECK(proto.speed() == 10);
  CHECK(proto.steer() == 0);
}

TEST(issue110_key_only_inside_string_value_is_missing) {
  // The key appears ONLY inside a string value (no real "speed" member).
  // Must be treated as missing -> no drive, no wrong value.
  resetProto();
  proto.injectLine("{\"note\":\"x\"speed\": 55\",\"cmd\":\"drive\"}");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 0);
  CHECK(capturedContains("\"code\":\"missing\""));
}

TEST(issue110_existing_valid_lines_parse_identically) {
  // Acceptance: existing valid lines still parse identically.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":0}");
  CHECK(proto.speed() == 50);
  CHECK(proto.steer() == 0);
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":45}");
  CHECK(proto.pan() == 45);
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt\",\"angle\":30}");
  CHECK(proto.tilt() == 30);
  resetProto();
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":20}");
  CHECK(proto.pan() == 110);   // 90 + 20
  resetProto();
  proto.injectLine("{\"cmd\":\"tilt-rel\",\"delta\":-10}");
  CHECK(proto.tilt() == 80);   // 90 - 10
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":-80,\"steer\":0}");
  CHECK(proto.speed() == -80);
}

// ===========================================================================
// Issue #159 — JSON extractor hardening (OOB read, int overflow, escaping)
// ===========================================================================

// ---------------------------------------------------------------------------
// Trailing backslash. The lookups below are for keys that are ABSENT, so the
// scanner must walk through the string that ends in '\' before giving up.
// The exact-size heap buffer (strlen+1, NUL included) ends right at the
// backslash, so a read past the NUL lies outside the allocation (visible
// under ASan/valgrind; run_tests.sh has no sanitizer).
// ---------------------------------------------------------------------------
TEST(issue159_trailing_backslash_absent_key_scan_stops_at_nul) {
  const char* src = "{\"cmd\":\"drive\",\"note\":\"abc\\";   // ends in '\'
  size_t n = strlen(src);
  char* exact = (char*)malloc(n + 1);
  CHECK(exact != nullptr);
  if (!exact) return;
  memcpy(exact, src, n + 1);
  CHECK(SerialProto::findTopLevelKey(exact, "steer") == nullptr);
  CHECK(SerialProto::findTopLevelKey(exact, "speed") == nullptr);
  // A key before the unterminated string is still found.
  CHECK(SerialProto::findTopLevelKey(exact, "note") != nullptr);
  free(exact);
}

TEST(issue159_trailing_backslash_only_string_is_unterminated) {
  // The whole line is an open string ending in '\' (scan starts right at it).
  const char* src = "{\"a\\";
  size_t n = strlen(src);
  char* exact = (char*)malloc(n + 1);
  CHECK(exact != nullptr);
  if (!exact) return;
  memcpy(exact, src, n + 1);
  CHECK(SerialProto::findTopLevelKey(exact, "b") == nullptr);
  free(exact);
}

TEST(issue159_trailing_backslash_line_absent_speed_is_missing) {
  // Through the real line reader: the scan for "speed" and "steer" runs
  // through the unterminated "abc\ string. Both absent -> missing, no drive.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"note\":\"abc\\");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"missing\",\"field\":\"speed\"}"));
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"note\":\"abc\\");
  CHECK(proto.pan() == 90);
  CHECK(capturedContains("\"code\":\"missing\",\"field\":\"angle\""));
}

TEST(issue159_trailing_backslash_cmd_string_unterminated) {
  // cmd itself is an unterminated string: ignored, no ack, no drive.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\\");
  CHECK(proto.speed() == 0);
  CHECK(!capturedContains("\"type\":\"ack\""));
  CHECK(!capturedContains("\"type\":\"error\""));
}

// ---------------------------------------------------------------------------
// Integer overflow / non-numeric values: a PRESENT key whose value is not an
// int in range is rejected like an out-of-range value (range error for that
// field, command not executed). A truly ABSENT key keeps the old behaviour.
// ---------------------------------------------------------------------------
TEST(issue159_overflowing_speed_is_range_error_not_wrapped) {
  // 4294967551 wraps to 255 on a 32-bit long (ESP8266): must NOT drive.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":4294967551}");
  CHECK(proto.speed() == 0);
  CHECK(host_pwm[PWMA] == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
  CHECK(!capturedContains("\"type\":\"ack\""));
}

TEST(issue159_huge_speed_with_valid_steer_does_not_drive_speed) {
  // Before: speed silently became 0 and the robot turned on the spot.
  // Now: the present-but-overflowing speed is a range error and the whole
  // command is rejected (no ack, steer is not applied either).
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":99999999999999999999,\"steer\":10}");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 0);
  CHECK(host_pwm[PWMA] == 0);
  CHECK(host_pwm[PWMB] == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
  CHECK(!capturedContains("\"type\":\"ack\""));
  // 2^64+10 wraps to 10 on a 64-bit long (the host): a wrap-to-small value
  // that a naive parser would drive at speed 10. It must be rejected too.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":18446744073709551626,\"steer\":10}");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 0);
  CHECK(host_pwm[PWMA] == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
  CHECK(!capturedContains("\"type\":\"ack\""));
}

TEST(issue159_present_invalid_steer_rejects_whole_drive) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":-4294967551}");
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"steer\"}"));
  CHECK(!capturedContains("\"type\":\"ack\""));
}

TEST(issue159_non_numeric_value_is_range_error) {
  // A present, quoted "50" is not an integer: rejected, not silently 0.
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":\"50\",\"steer\":0}");
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
}

TEST(issue159_overflowing_negative_speed_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":-4294967551}");
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\"}"));
}

TEST(issue159_overflowing_angle_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"angle\":4294967551}");
  CHECK(proto.pan() == 90);   // unchanged
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"angle\"}"));
}

TEST(issue159_overflowing_sweep_field_is_range_error) {
  resetProto();
  proto.injectLine("{\"cmd\":\"sweep\",\"axis\":\"pan\",\"from\":0,\"to\":180,\"steps\":99999999999999999999}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"steps\"}"));
  CHECK(!proto.sweepActive());
}

TEST(issue159_int_range_boundaries_parse) {
  // INT_MAX and INT_MIN are parsed (-> range error for delta, the value is
  // out of the command's range) rather than being invalid input.
  resetProto();
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":2147483647}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"delta\"}"));
  resetProto();
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":-2147483648}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"delta\"}"));
  // One past INT_MAX is outside the int range -> invalid -> range error too.
  resetProto();
  proto.injectLine("{\"cmd\":\"pan-rel\",\"delta\":2147483648}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"delta\"}"));
  CHECK(proto.pan() == 90);
}

TEST(issue159_absent_speed_keeps_partial_drive_behaviour) {
  // Documented: a truly absent axis is set to 0 (only steer given).
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"steer\":30}");
  CHECK(proto.speed() == 0);
  CHECK(proto.steer() == 30);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
}

// ---------------------------------------------------------------------------
// Unescaped SSID: get_wifi echoes netState.ssid. Quotes, backslashes and
// control characters must be escaped so the line stays valid JSON.
// ---------------------------------------------------------------------------
TEST(issue159_wifi_ssid_quote_and_backslash_are_escaped) {
  resetProto();
  netState.mode = "sta";
  netState.ip = "192.168.1.42";
  netState.ssid = "my\"net\\x";
  proto.injectLine("{\"cmd\":\"get_wifi\"}");
  CHECK(capturedHasLine(
      "{\"type\":\"wifi\",\"ssid\":\"my\\\"net\\\\x\",\"mode\":\"sta\",\"ip\":\"192.168.1.42\"}"));
  netState.ssid = "";
  netState.ip = "";
  netState.mode = "";
}

TEST(issue159_wifi_ssid_control_chars_are_escaped) {
  resetProto();
  netState.mode = "sta";
  netState.ip = "192.168.1.42";
  netState.ssid = String("a") + char(0x01) + "b\n";
  proto.injectLine("{\"cmd\":\"get_wifi\"}");
  CHECK(capturedHasLine(
      "{\"type\":\"wifi\",\"ssid\":\"a\\u0001b\\u000a\",\"mode\":\"sta\",\"ip\":\"192.168.1.42\"}"));
  netState.ssid = "";
  netState.ip = "";
  netState.mode = "";
}

TEST(issue159_wifi_long_ssid_is_truncated_to_valid_line) {
  // 150 quotes escape to 300 bytes, more than the 199-byte escaped-SSID
  // budget. The emitter must not overflow, must not split an escape, and
  // must still close the string and the object. 99 quotes (198 bytes) fit.
  resetProto();
  netState.mode = "sta";
  netState.ip = "192.168.1.42";
  netState.ssid = "";
  for (int i = 0; i < 150; i++) netState.ssid += "\"";
  proto.injectLine("{\"cmd\":\"get_wifi\"}");
  std::string want = "{\"type\":\"wifi\",\"ssid\":\"";
  for (int i = 0; i < 99; i++) want += "\\\"";
  want += "\",\"mode\":\"sta\",\"ip\":\"192.168.1.42\"}";
  CHECK(capturedContains((want + "\n").c_str()));
  netState.ssid = "";
  netState.ip = "";
  netState.mode = "";
}

// ---------------------------------------------------------------------------
// Issue #158 — over-long lines are discarded, never truncated and run.
// The line buffer holds 255 content bytes (lineBuf_[256] minus the NUL).
// ---------------------------------------------------------------------------

// Build a line of exactly `total` bytes: a valid drive prefix, then a
// padding string value that makes up the rest. Truncating the line would
// still leave a parseable drive command (speed 50), so these tests fail if
// the truncated head is executed.
static std::string paddedDriveLine(size_t total) {
  std::string prefix = "{\"cmd\":\"drive\",\"speed\":50,\"steer\":0,\"pad\":\"";
  std::string suffix = "\"}";
  size_t padLen = total - prefix.size() - suffix.size();
  return prefix + std::string(padLen, 'x') + suffix;
}

TEST(serial_overlong_line_not_executed_and_reports_overflow) {
  resetProto();
  std::string line = paddedDriveLine(300);
  host_feed_serial(line + "\n");
  proto.loop();
  CHECK(proto.seq() == 0);                 // not executed, no ack
  CHECK(proto.speed() == 0);
  CHECK(host_pwm[PWMA] == 0);              // motors untouched
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"overflow\"}"));
  CHECK(!capturedContains("\"type\":\"ack\""));
}

TEST(serial_line_after_overflow_is_read_normally) {
  resetProto();
  std::string line = paddedDriveLine(300);
  host_feed_serial(line + "\n{\"cmd\":\"pan\",\"angle\":30}\n");
  proto.loop();
  CHECK(proto.pan() == 30);                // next line works
  CHECK(proto.speed() == 0);               // overflowed line never ran
  CHECK(proto.seq() == 1);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"overflow\"}"));
}

TEST(serial_overflow_spanning_chunks_is_discarded) {
  resetProto();
  std::string line = paddedDriveLine(400);
  // Deliver the long line in two chunks, as byte-by-byte serial would.
  host_feed_serial(line.substr(0, 200));
  proto.loop();
  CHECK(proto.seq() == 0);
  host_feed_serial(line.substr(200) + "\n");
  proto.loop();
  CHECK(proto.seq() == 0);
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"overflow\"}"));
}

TEST(serial_max_length_line_still_works) {
  resetProto();
  std::string line = paddedDriveLine(255);  // exactly the buffer capacity
  host_feed_serial(line + "\n");
  proto.loop();
  CHECK(proto.speed() == 50);
  CHECK(proto.seq() == 1);
  CHECK(!capturedContains("\"code\":\"overflow\""));
}

TEST(serial_max_length_line_with_crlf_still_works) {
  resetProto();
  std::string line = paddedDriveLine(255);  // 255 content bytes + CRLF
  host_feed_serial(line + "\r\n");
  proto.loop();
  CHECK(proto.speed() == 50);
  CHECK(proto.seq() == 1);
  CHECK(!capturedContains("\"code\":\"overflow\""));
}

TEST(serial_256_byte_line_overflows) {
  resetProto();
  std::string line = paddedDriveLine(256);  // one byte past capacity
  host_feed_serial(line + "\n");
  proto.loop();
  CHECK(proto.seq() == 0);
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"overflow\"}"));
}

TEST(serial_injected_overlong_line_reports_overflow) {
  resetProto();
  std::string line = paddedDriveLine(300);
  proto.injectLine(line.c_str());
  CHECK(proto.seq() == 0);
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"overflow\"}"));
}

// ---------------------------------------------------------------------------
// Issue #137 — optional request id echoed in ack/error
// ---------------------------------------------------------------------------
TEST(issue137_ack_echoes_request_id) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":50,\"steer\":0,\"id\":7}");
  CHECK(proto.speed() == 50);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1,\"id\":7}"));
}

TEST(issue137_error_echoes_request_id) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":999,\"steer\":0,\"id\":9}");
  CHECK(proto.speed() == 0);
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"range\",\"field\":\"speed\",\"id\":9}"));
}

TEST(issue137_missing_field_error_echoes_request_id) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"id\":3}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"missing\",\"field\":\"angle\",\"id\":3}"));
}

TEST(issue137_line_without_id_gets_no_id_in_reply) {
  resetProto();
  // A keep-alive style drive (no id) must not carry an id in its ack, and
  // an id on a previous line must not leak into the next reply.
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":10,\"steer\":0,\"id\":4}");
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":20,\"steer\":0}");
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1,\"id\":4}"));
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":2}"));
  CHECK(!capturedContains("\"seq\":2,\"id\""));
}

TEST(issue137_non_integer_id_is_not_echoed) {
  resetProto();
  proto.injectLine("{\"cmd\":\"drive\",\"speed\":10,\"steer\":0,\"id\":\"abc\"}");
  CHECK(proto.speed() == 10);
  CHECK(capturedHasLine("{\"type\":\"ack\",\"seq\":1}"));
}

TEST(issue137_negative_id_is_echoed_intact) {
  resetProto();
  proto.injectLine("{\"cmd\":\"pan\",\"id\":-2147483648}");
  CHECK(capturedHasLine("{\"type\":\"error\",\"seq\":0,\"code\":\"missing\",\"field\":\"angle\",\"id\":-2147483648}"));
}
