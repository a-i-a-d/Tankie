// Unit tests for the battery voltage measurement (tankie/batt.cpp,
// extracted from tankie.ino) - issue #5.
//
// getBatVoltage() averages 10 ADC samples from the BAT pin (A0), converts
// the average to the divider voltage (V = adc/1023 * 3.3) and scales it up
// by the R1/R2 divider ratio:
//
//   Tvoltage = (adc_avg/1023 * 3.3) / (R2 / (R1 + R2))
//            = (adc_avg/1023 * 3.3) * (R1 + R2) / R2
//
// Tankie's divider is R1 = 330 kOhm, R2 = 33 kOhm -> a 11x multiplier
// ((330k + 33k) / 33k). Note: the code scales by (R1+R2)/R2, i.e. it treats
// the ADC reading as the voltage across R2 and adds the R1 drop on top.
// The tests lock in the CURRENT behavior of the firmware code, whatever
// that is - if the math is ever "fixed", these tests must be updated.
#include "test_main.h"
#include <Arduino.h>
#include "config.h"
#include "batt.h"
#include "config_serial.h"
#include "SparkFun_TB6612.h"
#include "tankdrive.h"
#include "serialproto.h"
#include <Servo.h>
#include <string>

// The divider the tank actually uses.
static const float R1 = 330000.0f;
static const float R2 = 33000.0f;

static void resetAdc(int value) {
  for (int i = 0; i < 64; i++) host_adc[i] = 0;
  host_adc_reads = 0;
  host_set_adc(BAT, value);
}

TEST(batt_zero_adc_is_zero_volts) {
  resetAdc(0);
  CHECK_NEAR(getBatVoltage(R1, R2), 0.0, 0.001);
}

TEST(batt_full_scale_adc) {
  // 1023/1023 * 3.3 = 3.3 V on the rail, * 11 (divider) = 36.3 V.
  resetAdc(1023);
  CHECK_NEAR(getBatVoltage(R1, R2), 36.3, 0.01);
}

TEST(batt_half_scale_adc) {
  // 511/1023 * 3.3 = 1.64839... V on the rail, * 11 = 18.13226... V.
  resetAdc(511);
  CHECK_NEAR(getBatVoltage(R1, R2), 18.1323, 0.01);
}

TEST(batt_typical_charged_pack) {
  // A 12 V pack (6x 2.0 V cells) puts 12/11 = 1.0909... V on the rail ->
  // adc ~= 1.0909/3.3*1023 = 337.8, use 338.
  resetAdc(338);
  CHECK_NEAR(getBatVoltage(R1, R2), 11.9935, 0.01);
}

TEST(batt_averages_ten_samples) {
  // The function must take exactly 10 samples (the average is /10.0).
  resetAdc(500);
  host_adc_reads = 0;
  getBatVoltage(R1, R2);
  CHECK_EQ_INT(host_adc_reads, 10);
}

TEST(batt_reads_the_bat_pin) {
  // The samples must come from the BAT pin (A0), not some other pin.
  resetAdc(0);
  host_set_adc(0, 999);  // a different pin
  host_adc_reads = 0;
  float v = getBatVoltage(R1, R2);
  CHECK_NEAR(v, 0.0, 0.001);  // still zero -> BAT pin was read, not pin 0
}

TEST(batt_custom_divider_ratio) {
  // With R1 == R2 the ratio is 2, not 10: 511/1023*3.3*2 = 3.299.
  resetAdc(511);
  CHECK_NEAR(getBatVoltage(1000.0f, 1000.0f), 3.299, 0.01);
}

// ---------------------------------------------------------------------------
// Cached battery reading (issue #142)
//
// SerialProto must report the cached value and must not sample the ADC when
// it emits a state message (it used to call getBatVoltage() after every
// acked command, which blocks ~10 ms).
// ---------------------------------------------------------------------------
static Motor batMotorL(AIN1, AIN2, PWMA, STBY);
static Motor batMotorR(BIN1, BIN2, PWMB, STBY);
static TankDrive batTank(&batMotorL, &batMotorR);
static Servo batPan;
static Servo batTilt;
static SerialProto batProto(&batTank, &batPan, &batTilt, batVoltageCached, 330000.0f, 33000.0f);

TEST(batt_cached_update_samples_and_stores) {
  resetAdc(511);
  host_adc_reads = 0;
  CHECK_NEAR(batUpdate(R1, R2), 18.1323, 0.01);
  CHECK_EQ_INT(host_adc_reads, 10);
}

TEST(batt_cached_read_does_not_sample_adc) {
  resetAdc(511);
  batUpdate(R1, R2);
  host_adc_reads = 0;
  host_set_adc(BAT, 1023);   // the ADC now says something else
  CHECK_NEAR(batVoltageCached(R1, R2), 18.1323, 0.01);  // still the cached value
  CHECK_EQ_INT(host_adc_reads, 0);
}

TEST(batt_state_message_uses_cache_not_adc) {
  // Cache a value, then change the ADC: a command's state line must report
  // the cached voltage and must not touch the ADC.
  resetAdc(511);
  batUpdate(R1, R2);
  host_set_adc(BAT, 0);
  host_adc_reads = 0;

  host_set_millis(0);
  batProto.begin();
  Serial.clearCapture();
  batProto.injectLine("{\"cmd\":\"drive\",\"speed\":10,\"steer\":0}");

  CHECK_EQ_INT(host_adc_reads, 0);
  const std::string& cap = Serial.captured();
  CHECK(cap.find("\"type\":\"state\"") != std::string::npos);
  CHECK(cap.find("\"battery\":18.13") != std::string::npos);
  CHECK(cap.find("\"battery\":0.00") == std::string::npos);
}

TEST(batt_periodic_state_uses_cache_not_adc) {
  // The 1 Hz state broadcast from SerialProto::loop() also reads the cache.
  resetAdc(511);
  batUpdate(R1, R2);
  host_set_adc(BAT, 0);
  host_adc_reads = 0;

  host_set_millis(0);
  batProto.begin();
  Serial.clearCapture();
  host_set_millis(1500);
  batProto.loop();

  CHECK_EQ_INT(host_adc_reads, 0);
  CHECK(Serial.captured().find("\"battery\":18.13") != std::string::npos);
}
