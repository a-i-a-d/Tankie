// Serial control protocol (NDJSON over UART0) — issue #29.
//
// Line-oriented JSON for realtime tank control over the USB-serial link.
// The ESP8266 is the single entry point for motor/servo commands; all
// validation + clamping happens here (the only entry point, per issue #29).
//
// Pi → ESP (commands), one object per line:
//   {"cmd":"drive","speed":50,"steer":0}
//   {"cmd":"pan","angle":90}
//   {"cmd":"tilt","angle":30}
//   {"cmd":"pan-rel","delta":+20}          (issue #31)
//   {"cmd":"tilt-rel","delta":-10}         (issue #31)
//   {"cmd":"center"}                       (issue #31)
//   {"cmd":"sweep","axis":"pan","from":0,"to":180,"steps":20}  (issue #31)
//   {"cmd":"stop"}
//   {"cmd":"set_wifi","ssid":"tankie-lan","pass":"hunter2","ip":"192.168.178.126","gateway":"192.168.178.1"}
//        (issue #56: store the WiFi config in the EEPROM sector and reboot
//         to apply; "reset":true clears the stored WiFi config, not the OTA login)
//   {"cmd":"get_wifi"}                  (issue #56: echo ssid/mode/ip)
//   {"cmd":"reboot"}                    (issue #56: reboot the ESP on demand,
//        e.g. so a Pi-only agent can restart the tank without power-cycling)
//   {"cmd":"set_ota_auth","user":"Tankie","password":"Tankie"}
//        (issue #201: store the OTA login (ElegantOTA HTTP Basic) in the EEPROM
//         config and apply it at once. user 1-32 printable ASCII without ':',
//         password 4-64 printable ASCII. No reboot. The password is never
//         echoed: the reply is the plain ack/error.)
//   {"cmd":"hello"}                    (issue #212: re-send the hello line below;
//        read-only, no ack, no seq bump. Additive: proto stays 2, and older
//        proto-2 firmware ignores the unknown command)
//   any command may carry an optional integer "id" (issue #137), e.g.
//   {"cmd":"pan","angle":90,"id":7}; the ESP echoes it in that command's reply
//
// ESP → Pi (responses), one object per line:
//   {"type":"hello","proto":2,"fw":"v0.1-serial"}
//   {"type":"ack","seq":1}
//   {"type":"error","seq":2,"code":"range","field":"speed"}
//   {"type":"ack","seq":3,"id":7}     (issue #137: a command that carried an
//   {"type":"error",...,"id":8}        integer "id" gets it echoed back in its
//                                      ack/error; lines without one do not)
//   {"type":"watchdog"}
//   {"type":"sweep","axis":"pan","done":true}    (issue #31, on completion)
//   {"type":"state","seq":1,"battery":7.42,"speed":50,"steer":0,"pan":90,"tilt":90,
//    "net_mode":"sta"|"ap","net_ip":"192.168.x.y"}   (issue #46)
//
// Non-JSON lines (e.g. Serial.println debug output) are ignored, so the
// protocol coexists safely with console logging (issue #29, T7).
//
// See issue #29 for the full protocol specification and issue #31 for the
// pan/tilt improvements (relative moves, centering, sweep).

#ifndef _SERIALPROTO_H_
#define _SERIALPROTO_H_

#include "Arduino.h"
#include "config_serial.h"
#include "tankdrive.h"

class Servo;  // full definition in <Servo.h> (esp8266 core) or tests/shims

class SerialProto {
public:
  // tank        - the drive controller (motors)
  // panServo    - pan servo (SG90)
  // tiltServo   - tilt servo (SG90)
  // getBattery  - battery voltage reader; must NOT block. The sketch passes
  //               batVoltageCached (batt.cpp, issue #142), not getBatVoltage
  // R1, R2      - the voltage-divider resistors passed to getBattery
  SerialProto(TankDrive* tank, Servo* panServo, Servo* tiltServo,
              float (*getBattery)(float R1, float R2), float R1, float R2);

  void begin();   // reset state + emit the hello handshake
  void loop();    // non-blocking: read lines, watchdog, sweep step, 1 Hz state

  // --- State accessors ---
  unsigned long seq() const { return seq_; }
  bool          watchdogFired() const { return watchdogFired_; }
  int           speed() const { return speed_; }
  int           steer() const { return steer_; }
  int           pan()   const { return pan_; }
  int           tilt()  const { return tilt_; }
  bool          sweepActive() const { return sweepActive_; }
  // True while a set_wifi save/reset is pending a reboot (issue #56).
  bool          rebootPending() const { return rebootPending_; }

  // Issue #201: hook run by set_ota_auth after the new OTA login is stored,
  // so the sketch can apply it (ElegantOTA.setAuth). Gets the validated user
  // and password; the hook must not log the password.
  void setOtaAuthHook(void (*hook)(const char* user, const char* pass)) { otaAuthHook_ = hook; }

  // Issue #153: optional hook run before (and again right before the restart
  // of) a pending reboot, so the sketch can stop the motors.
  void setPreRebootHook(void (*hook)()) { preRebootHook_ = hook; }

  // Test hook: inject a command line directly (bypasses Serial).
  void injectLine(const char* line);

  // Locate a top-level key in a flat, single-line JSON object, skipping
  // over quoted string values so a key name appearing *inside* a string
  // value is never mistaken for the field (issue #110).
  static const char* findTopLevelKey(const char* json, const char* key);

  // Result of reading an integer field (issue #159):
  //   JSON_INT_ABSENT  - the key is not a top-level member (or has no value)
  //   JSON_INT_OK      - the key is present and its value is an int in range
  //   JSON_INT_INVALID - the key is present but the value is not a number,
  //                      or is outside the int range (never wrapped)
  // Callers reject INVALID like an out-of-range value; ABSENT keeps the
  // documented per-command behaviour (e.g. a partial drive).
  enum JsonIntStatus { JSON_INT_ABSENT = 0, JSON_INT_OK = 1, JSON_INT_INVALID = 2 };
  static JsonIntStatus jsonIntField(const char* json, const char* key, int* out);

private:
  // Line reader state
  // Holds up to sizeof(lineBuf_) - 1 = 255 bytes of line content plus the
  // NUL terminator. A line longer than that is never truncated and run:
  // lineOverflow_ is set, the rest of the line is discarded, and the
  // newline emits {"type":"error","code":"overflow"} (issue #158).
  char   lineBuf_[256];   // issue #56: a full-cap set_wifi line (64-char ssid+pass) is ~217 B
  size_t lineLen_;
  bool   lineOverflow_;

  // Protocol state
  unsigned long seq_;
  // Issue #137: the optional "id" of the line being handled. hasCmdId_ is
  // true only inside handleLine() for a line that carried a valid integer id;
  // emitAck()/emitError() echo it when set.
  bool          hasCmdId_;
  int           cmdId_;
  bool          watchdogFired_;
  bool          rebootPending_;   // issue #56: set_wifi save/reset awaiting reboot
  void        (*preRebootHook_)() = nullptr;   // issue #153
  void        (*otaAuthHook_)(const char* user, const char* pass) = nullptr;   // issue #201
  void          haltForReboot();
  unsigned long lastDriveCmdMs_;
  unsigned long lastStateBroadcastMs_;

  // Current state (for state broadcasts)
  int speed_;
  int steer_;
  int pan_;
  int tilt_;

  // Sweep state (issue #31): a time-based sweep across a range, stepped
  // non-blockingly from loop(). from_/to_ are the endpoints, steps_ the
  // number of positions, stepIdx_ the next position to apply,
  // nextStepMs_ when it is due, sweepAxis_ which servo moves.
  bool          sweepActive_;
  int           sweepAxis_;    // 0 = pan, 1 = tilt
  int           from_;
  int           to_;
  int           steps_;
  int           stepIdx_;
  unsigned long nextStepMs_;

  // Dependencies
  TankDrive* tank_;
  Servo*     panServo_;
  Servo*     tiltServo_;
  float (*getBattery_)(float R1, float R2);
  float R1_;
  float R2_;

  // Emission (ESP → Pi)
  void emit(const char* s);
  void emitHello();
  void emitAck();
  // field == NULL omits the field (e.g. code "overflow", issue #158).
  void emitError(const char* code, const char* field);
  void emitWatchdog();
  void emitSweepDone();
  void emitState();
  void emitWifi(const char* ssid, const char* mode, const char* ip);   // issue #56

  // Command handling (Pi → ESP)
  void handleLine(const char* line, size_t len);   // sets/clears hasCmdId_
  void dispatchLine(const char* line, size_t len); // the command switch
  void handleDrive(int speed, int steer);
  void handlePan(int angle);
  void handleTilt(int angle);
  void handlePanRel(int delta);
  void handleTiltRel(int delta);
  void handleCenter();
  void handleSweep(int axis, int from, int to, int steps);
  void handleStop();
  void handleSetWifi(const char* line);     // issue #56
  void handleGetWifi();                     // issue #56
  void handleReboot();                      // issue #56
  void handleSetOtaAuth(const char* line);  // issue #201
  void checkWatchdog();
  void stepSweep();
  void readSerial();

  // Minimal JSON field extractors (no external dependency).
  static bool jsonGetString(const char* json, const char* key,
                            char* out, size_t outSize);
  static bool jsonGetBool(const char* json, const char* key, bool* out);
};

#endif
