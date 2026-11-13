// Runs the real protocol-3 sketch against a fake TPIC6B595 shift chain and 32
// fake latching relays. Host-only; never touches a board.
#include <cassert>
#include <cstdio>
#include <iostream>
#include <string>
#include <vector>
#include "Arduino.h"
#include "SPI.h"
#include "../../arduino/breakout_box_4x8/breakout_box_4x8.ino"

// Independent restatement of the README coil table: offset within a row's 16 bits.
const int SET_OFFSET[8] = {0, 2, 4, 6, 15, 13, 8, 10};
const int RESET_OFFSET[8] = {1, 3, 5, 7, 14, 12, 9, 11};

uint8_t chain[8] = {}, storage[8] = {};  // chain[0] is ICi1, chain[7] is ICi8.
bool relay[4][8] = {};                   // Physical contact state, retained like a latching relay.
int adc = 512, failPowerAfterPulses = -1;
uint8_t corruptEcho = 0;
bool enabled = false;
unsigned long enabledAt = 0, disabledAt = 0;
bool anyPulse = false;

struct Pulse {
  std::vector<int> sets, resets;  // relay index 8*row + (device - 1)
  uint8_t bytes[8];
};
std::vector<Pulse> pulses;

inline void onDelay(unsigned long ms) { fakeMillis += ms; }
inline int onAnalogRead(int) { return adc; }

inline uint8_t onSpiTransfer(uint8_t value) {
  const uint8_t out = chain[7];
  for (int i = 7; i > 0; --i) chain[i] = chain[i - 1];
  chain[0] = value;
  return out ^ corruptEcho;
}

bool coilOn(int row, int offset) {
  return storage[2 * row + offset / 8] & (1U << (offset % 8));
}

inline void onDigitalWrite(int pin, int value) {
  if (pin == LATCH && value == HIGH) memcpy(storage, chain, sizeof(storage));
  if (pin != ENABLE_N) return;
  if (value == LOW && !enabled) {
    enabled = true;
    if (anyPulse) assert(fakeMillis - disabledAt >= 2);  // Settling margin between pulses.
    anyPulse = true;
    enabledAt = fakeMillis;
    Pulse pulse;
    memcpy(pulse.bytes, storage, sizeof(storage));
    int energized = 0;
    for (int byte = 0; byte < 8; ++byte)
      for (int bit = 0; bit < 8; ++bit) energized += (storage[byte] >> bit) & 1;
    assert(energized >= 1 && energized <= 4);  // Never more than four coils at once.
    for (int row = 0; row < 4; ++row) {
      for (int device = 0; device < 8; ++device) {
        const bool set = coilOn(row, SET_OFFSET[device]);
        const bool reset = coilOn(row, RESET_OFFSET[device]);
        assert(!(set && reset));  // Both coils of one relay must never be energized.
        if (set) { relay[row][device] = true; pulse.sets.push_back(8 * row + device); }
        if (reset) { relay[row][device] = false; pulse.resets.push_back(8 * row + device); }
      }
    }
    pulses.push_back(pulse);
    if (failPowerAfterPulses >= 0 && --failPowerAfterPulses < 0) adc = 300;
  } else if (value == HIGH && enabled) {
    enabled = false;
    assert(fakeMillis - enabledAt >= 10);  // Panasonic minimum pulse width.
    disabledAt = fakeMillis;
  }
}

std::string send(const std::string &text) {
  Serial.output.str("");
  Serial.output.clear();
  Serial.input += text;
  while (Serial.available()) loop();
  return Serial.output.str();
}

uint32_t physicalMask() {
  uint32_t mask = 0;
  for (int row = 0; row < 4; ++row)
    for (int device = 0; device < 8; ++device)
      if (relay[row][device]) mask |= uint32_t(1) << (8 * row + device);
  return mask;
}

std::string hexMask(uint32_t mask) {
  char text[9];
  std::snprintf(text, sizeof(text), "%08X", static_cast<unsigned>(mask));
  return text;
}

// Every SET pulse of one command precedes every RESET pulse.
void checkAdditionsFirst(size_t from) {
  bool removing = false;
  for (size_t i = from; i < pulses.size(); ++i) {
    if (!pulses[i].resets.empty()) removing = true;
    if (removing) assert(pulses[i].sets.empty());
  }
}

std::string write(uint32_t mask) {
  const size_t before = pulses.size();
  const std::string reply = send("W" + hexMask(mask) + "\n");
  checkAdditionsFirst(before);
  return reply;
}

int main() {
  relay[0][2] = relay[0][4] = relay[1][1] = true;  // Arbitrary contacts left latched before boot.
  const uint32_t before = physicalMask();
  setup();
  assert(Serial.baud == 500000);
  assert(pulses.empty() && physicalMask() == before);  // Boot never pulses a coil.
  assert(send("I\n") == "EBB4X8 3\n");
  assert(send("P\n") == "P512\n");
  assert(send("G\n") == "S????\n");
  assert(send("R\n") == "B????????\n");

  // Unknown rows: SET the requested contact, then RESET all 31 others, four at a time.
  size_t start = pulses.size();
  assert(write(0x00000001) == "B00000001\n");
  assert(physicalMask() == 0x00000001);
  assert(pulses.size() - start == 1 + 8);
  assert(pulses[start].sets.size() == 1 && pulses[start].sets[0] == 0);

  // sm's starting geometry [S D A B] = [1 6 2 5]: one pulse of three new contacts.
  start = pulses.size();
  assert(write(0x10022001) == "B10022001\n");
  assert(pulses.size() - start == 1 && pulses[start].sets.size() == 3);
  assert(send("G\n") == "S1625\n");

  // Several contacts on one measurement pin.
  assert(write(0x10022081) == "B10022081\n");
  assert(physicalMask() == 0x10022081);
  assert(send("G\n") == "S*625\n");
  assert(send("R\n") == "B10022081\n");

  // A no-change request sends no pulse.
  start = pulses.size();
  assert(write(0x10022081) == "B10022081\n");
  assert(pulses.size() == start);

  // Mixed additions and removals across several batches.
  for (uint32_t mask : {0x000000FFu, 0xFFFFFFFFu, 0x00000000u, 0x80000000u, 0x5A3C0F81u, 0x00000000u}) {
    assert(write(mask) == "B" + hexMask(mask) + "\n");
    assert(physicalMask() == mask);
  }

  // Each single crosspoint maps to its README coil bit (from all open, known).
  for (int row = 0; row < 4; ++row) {
    for (int device = 0; device < 8; ++device) {
      const uint32_t bit = uint32_t(1) << (8 * row + device);
      start = pulses.size();
      assert(write(bit) == "B" + hexMask(bit) + "\n");
      assert(pulses.size() - start == 1);
      const Pulse &set = pulses[start];
      assert(set.sets.size() == 1 && set.resets.empty() && set.sets[0] == 8 * row + device);
      uint8_t expected[8] = {};
      expected[2 * row + SET_OFFSET[device] / 8] = uint8_t(1U << (SET_OFFSET[device] % 8));
      assert(memcmp(set.bytes, expected, 8) == 0);
      assert(write(0) == "B00000000\n");
    }
  }

  // README transmission examples (bytes per chip, ICi1 first here).
  start = pulses.size();
  write(0x00000001);
  assert(pulses[start].bytes[0] == 0x01);
  write(0x00000010);  // M1-device5: SET then RESET M1-device1.
  assert(pulses[start + 1].bytes[1] == 0x80 && pulses[start + 1].bytes[0] == 0x00);
  assert(pulses[start + 2].bytes[0] == 0x02);  // RESET M1-device1.
  write(0x80000000);
  assert(pulses[start + 3].bytes[7] == 0x04);  // SET M4-device8.
  write(0);

  // Protocol-2 commands keep their meaning on top of the mask state.
  assert(send("A1625\n") == "S1625\n");
  assert(physicalMask() == 0x10022001);
  start = pulses.size();
  assert(send("M14\n") == "S4625\n");  // Make before break within the row.
  assert(pulses.size() - start == 2 && pulses[start].sets.size() == 1 && pulses[start + 1].resets.size() == 1);
  assert(send("M10\n") == "S0625\n");
  assert(write(0x10022089) == "B10022089\n");
  assert(send("M13\n") == "S3625\n");  // Several contacts collapse to the one requested.
  assert(physicalMask() == 0x10022004);
  assert(send("M50\n") == "E3\n" && send("M19\n") == "E3\n" && send("A1629\n") == "E3\n");

  // Framing and validation happen before any coil moves.
  start = pulses.size();
  assert(send("W0000000G\n") == "E3\n");
  assert(send("w00000000\n") == "E1\n");
  assert(send("W123\n") == "E1\n");
  assert(send("W000000000\n") == "E2\n");
  assert(send("X\n") == "E1\n");
  assert(send(std::string(1000, 'W') + "\n") == "E2\n");
  Serial.input += "W0000";
  loop();
  fakeMillis += 101;
  loop();
  assert(send("G\n") == "S3625\n");  // Abandoned partial line expired, not executed.
  assert(pulses.size() == start);
  assert(write(0x10022004) == "B10022004\n");
  assert(send("W10022004\n") == "B10022004\n");
  assert(send("Wa0022004\n") == "BA0022004\n");  // Lowercase hex accepted, uppercase reply.
  assert(physicalMask() == 0xA0022004);

  // Shift-echo mismatch: no pulse, every row unknown, E5.
  start = pulses.size();
  corruptEcho = 0x01;
  assert(send("W00000000\n") == "E5\n");
  corruptEcho = 0;
  assert(pulses.size() == start && physicalMask() == 0xA0022004);
  assert(send("R\n") == "B????????\n");

  // Power fault before a command: E4, contacts untouched; I and P still answer.
  adc = 300;
  assert(send("W00000000\n") == "E4\n");
  assert(send("I\n") == "EBB4X8 3\n");
  assert(send("P\n") == "P300\n");
  assert(pulses.size() == start);
  adc = 512;

  // Power fails after the first pulse of a change: stop, mark unknown, E5.
  assert(write(0x10022001) == "B10022001\n");
  start = pulses.size();
  failPowerAfterPulses = 0;
  assert(send("WFFFFFFFF\n") == "E5\n");
  assert(pulses.size() - start == 1);
  assert(send("G\n") == "E4\n");
  adc = 512;
  failPowerAfterPulses = -1;
  assert(send("G\n") == "S????\n");

  // Power fails during the only pulse of a change: still a failure.
  assert(write(0x10022001) == "B10022001\n");
  start = pulses.size();
  failPowerAfterPulses = 0;
  assert(send("W10022081\n") == "E5\n");
  assert(pulses.size() - start == 1);
  adc = 512;
  failPowerAfterPulses = -1;
  assert(send("R\n") == "B????????\n");

  // Explicit float-all resets all 32 relays, four coils per pulse.
  start = pulses.size();
  assert(send("F\n") == "S0000\n");
  assert(pulses.size() - start == 8 && physicalMask() == 0);
  assert(send("R\n") == "B00000000\n");

  // A reboot keeps contacts and forgets their state.
  assert(write(0x00000081) == "B00000081\n");
  start = pulses.size();
  setup();
  assert(pulses.size() == start && physicalMask() == 0x00000081);
  assert(send("G\n") == "S????\n");
  std::cout << "Firmware contract passed (fake shift chain, 32 latching relays, serial I/O)\n";
  return 0;
}
