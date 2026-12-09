// Host-only SPI substitute: the fake shift chain lives in contract.cpp.
#pragma once
#include "Arduino.h"

constexpr uint8_t MSBFIRST = 1, SPI_MODE0 = 0;
struct SPISettings {
  SPISettings(unsigned long, uint8_t, uint8_t) {}
};
inline uint8_t onSpiTransfer(uint8_t value);
struct FakeSPI {
  void begin() {}
  void beginTransaction(const SPISettings &) {}
  uint8_t transfer(uint8_t value) { return onSpiTransfer(value); }
};
inline FakeSPI SPI;
