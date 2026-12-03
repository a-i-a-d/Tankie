#ifndef _TANKIE_BATT_H_
#define _TANKIE_BATT_H_

// Battery voltage measurement (extracted from tankie.ino so it can be
// unit-tested on the host - issue #5).
//
// The ESP8266 ADC reads the battery pack through a R1/R2 voltage divider
// (R1 = 330 kOhm, R2 = 33 kOhm on Tankie). getBatVoltage() averages 10 ADC
// samples and converts them back to the pack voltage. The math is
// byte-for-byte the code that used to live in tankie.ino.
float getBatVoltage(float R1, float R2);

// Cached reading for the state messages (issue #142). getBatVoltage() blocks
// ~10 ms, so the sketch refreshes the cache about once a second with
// batUpdate() and everything else calls batVoltageCached(), which never
// samples the ADC once a value exists. batVoltageCached() has the same
// signature as getBatVoltage() so it can be injected as SerialProto's reader.
// The first call samples if the cache is still empty (R1/R2 of that call are
// used; the sketch always passes the same divider).
float batUpdate(float R1, float R2);        // sample now, store, return it
float batVoltageCached(float R1, float R2); // last stored value (samples if none)

#endif
