#include "batt.h"

#include "Arduino.h"
#include "config.h"

float getBatVoltage(float R1, float R2)
{
  float Tvoltage=0.0;
  float Vvalue=0.0,Rvalue=0.0;

  for(unsigned int i=0;i<10;i++)
  {
    Vvalue=Vvalue+analogRead(BAT);         //Read analog Voltage
    delay(1);
  }
  Vvalue=(float)Vvalue/10.0;
  Rvalue = (Vvalue * 3.3) / 1023.0;
  Tvoltage = Rvalue / (R2/(R1+R2));
  return(Tvoltage);
}

// ---------------------------------------------------------------------------
// Cached reading (issue #142)
//
// getBatVoltage() blocks for ~10 ms (10 samples with delay(1)). It is only
// refreshed by batUpdate(), which the sketch calls once in setup() and then
// about once a second from loop(). Everything that reports the battery
// (state messages) reads the cache instead of sampling the ADC.
// ---------------------------------------------------------------------------
static float batCachedV = 0.0f;
static bool  batCachedValid = false;

float batUpdate(float R1, float R2)
{
  batCachedV = getBatVoltage(R1, R2);
  batCachedValid = true;
  return batCachedV;
}

float batVoltageCached(float R1, float R2)
{
  // Sample on first access if nothing has been read yet, so a caller never
  // gets an uninitialised or stale-zero value by accident.
  if (!batCachedValid) return batUpdate(R1, R2);
  return batCachedV;
}
