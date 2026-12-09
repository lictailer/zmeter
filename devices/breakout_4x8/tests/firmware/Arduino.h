// Host-only Arduino substitutes. Never included in an Arduino build.
#pragma once
#include <cstdint>
#include <cstring>
#include <sstream>
#include <string>

constexpr int LOW = 0, HIGH = 1, OUTPUT = 1;
constexpr uint8_t A0 = 14, A2 = 16;
inline void onDigitalWrite(int pin, int value);
inline void onDelay(unsigned long ms);
inline int onAnalogRead(int pin);
inline void pinMode(int, int) {}
inline void digitalWrite(int pin, int value) { onDigitalWrite(pin, value); }
inline int analogRead(int pin) { return onAnalogRead(pin); }
inline unsigned long fakeMillis = 0;
inline unsigned long millis() { return fakeMillis; }
inline void delay(unsigned long ms) { onDelay(ms); }

struct __FlashStringHelper;
#define F(text) (reinterpret_cast<const __FlashStringHelper *>(text))

class FakeSerial {
public:
  unsigned long baud = 0;
  std::string input;
  std::ostringstream output;
  void begin(unsigned long value) { baud = value; }
  int available() { return static_cast<int>(input.size()); }
  int read() {
    if (input.empty()) return -1;
    const char value = input.front();
    input.erase(0, 1);
    return static_cast<unsigned char>(value);
  }
  size_t write(const uint8_t *data, size_t length) {
    output.write(reinterpret_cast<const char *>(data), static_cast<std::streamsize>(length));
    return length;
  }
  void print(const __FlashStringHelper *text) { output << reinterpret_cast<const char *>(text); }
  void print(char value) { output << value; }
  void print(int value) { output << value; }
};
inline FakeSerial Serial;
