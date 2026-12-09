#include <SPI.h>

// Electronic breakout box 4x8, firmware protocol 3 (EBB4X8 3).
// Derived from the protocol-2 sketch in github.com/dsyff/sm (commit ba3aaba),
// used with the author's permission. Protocol 3 keeps every protocol-2 command
// and adds full 32-relay masks (W, R), as proposed in that sketch's README.
// Classic 5 V ATmega328P Nano. See devices/breakout_4x8/README.md.
// All buffers have fixed size; no String, heap allocation, or EEPROM writes.
static const uint8_t LATCH = 10, ENABLE_N = A2, COIL_SENSE = A0;
// Coil bit offsets within one row's 16-bit block, indexed by device contact 1..8.
static const uint8_t SET_BITS[8] = {0, 2, 4, 6, 15, 13, 8, 10};
static const uint8_t RESET_BITS[8] = {1, 3, 5, 7, 14, 12, 9, 11};
static const uint8_t MAX_COILS_PER_PULSE = 4;  // ~112 mA, never all 32 through the 0.5 A PPTC.
// closed[row] bit (device - 1) is set when that crosspoint is closed.
static uint8_t closed[4] = {}, target[4] = {}, coils[8] = {};
static char command[9];
static uint8_t length = 0, known = 0;  // One known-state bit per measurement row.
static uint8_t coilCount = 0;
static bool overflow = false;
static unsigned long lastByte = 0;

// A0 senses half the coil rail against the Nano's nominal 5 V reference.
// This is a power-presence guard, not a calibrated voltage measurement.
static bool powerGood() {
  const int adc = analogRead(COIL_SENSE);
  return adc >= 450 && adc <= 575;
}

static void selectCoil(uint8_t row, uint8_t device, bool connect) {
  const uint8_t bit = connect ? SET_BITS[device - 1] : RESET_BITS[device - 1];
  coils[2 * row + bit / 8] |= uint8_t(1U << (bit % 8));
  ++coilCount;
}

static void clearCoils() {
  memset(coils, 0, sizeof(coils));
  coilCount = 0;
}

static bool pulse() {
  if (coilCount == 0) return true;
  if (!powerGood()) return false;
  // Outputs stay disabled until the entire 64-bit shift chain is verified.
  for (int8_t i = 7; i >= 0; --i) SPI.transfer(coils[i]);
  bool matched = true;
  for (int8_t i = 7; i >= 0; --i) matched &= SPI.transfer(coils[i]) == coils[i];
  if (!matched) return false;
  digitalWrite(LATCH, HIGH);
  digitalWrite(LATCH, LOW);
  digitalWrite(ENABLE_N, LOW);
  delay(10);  // Panasonic specifies a minimum 10 ms set/reset pulse.
  digitalWrite(ENABLE_N, HIGH);
  // Clear both registers after every pulse, with outputs still disabled.
  for (uint8_t i = 0; i < 8; ++i) SPI.transfer(0);
  digitalWrite(LATCH, HIGH);
  digitalWrite(LATCH, LOW);
  delay(2);  // Additional contact-settling margin, not continuity feedback.
  clearCoils();
  return powerGood();
}

// Adds one coil to the current batch and pulses once the batch is full.
static bool queueCoil(uint8_t row, uint8_t device, bool connect) {
  selectCoil(row, device, connect);
  return coilCount < MAX_COILS_PER_PULSE || pulse();
}

static char hexDigit(uint8_t value) {
  return value < 10 ? char('0' + value) : char('A' + value - 10);
}

static int8_t hexValue(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  return -1;
}

// S followed by one character per row: 0 open, 1..8 single contact, * several, ? unknown.
static void replyState() {
  char reply[6] = {'S', '?', '?', '?', '?', '\n'};
  for (uint8_t row = 0; row < 4; ++row) {
    if (!(known & (1U << row))) continue;
    const uint8_t value = closed[row];
    if (value == 0) {
      reply[row + 1] = '0';
    } else if ((value & (value - 1)) == 0) {
      uint8_t device = 1;
      while (!(value & (1U << (device - 1)))) ++device;
      reply[row + 1] = char('0' + device);
    } else {
      reply[row + 1] = '*';
    }
  }
  Serial.write(reinterpret_cast<const uint8_t *>(reply), sizeof(reply));
}

// B followed by the 32-bit mask as 8 hex digits, most significant first:
// rows M4, M3, M2, M1. An unknown row is shown as ??.
static void replyMask() {
  char reply[10] = {'B', '?', '?', '?', '?', '?', '?', '?', '?', '\n'};
  for (uint8_t row = 0; row < 4; ++row) {
    if (!(known & (1U << row))) continue;
    const uint8_t position = 1 + 2 * (3 - row);
    reply[position] = hexDigit(closed[row] >> 4);
    reply[position + 1] = hexDigit(closed[row] & 15);
  }
  Serial.write(reinterpret_cast<const uint8_t *>(reply), sizeof(reply));
}

static bool resetAll() {
  known = 0;
  clearCoils();
  for (uint8_t device = 1; device <= 8; ++device)
    for (uint8_t row = 0; row < 4; ++row)
      if (!queueCoil(row, device, false)) return false;
  if (!pulse()) return false;
  memset(closed, 0, sizeof(closed));
  known = 15;
  return true;
}

// Switches the requested rows to target[]. Every addition (SET) completes
// before any removal (RESET); at most four coils per pulse. Unknown rows get a
// SET for each requested contact and a RESET for every other contact.
static bool apply(uint8_t requested) {
  clearCoils();
  for (uint8_t row = 0; row < 4; ++row) {
    const uint8_t bit = 1U << row;
    if (!(requested & bit)) continue;
    for (uint8_t device = 1; device <= 8; ++device) {
      const uint8_t mask = 1U << (device - 1);
      if ((target[row] & mask) && (!(known & bit) || !(closed[row] & mask)))
        if (!queueCoil(row, device, true)) return false;
    }
  }
  if (!pulse()) return false;
  for (uint8_t row = 0; row < 4; ++row) {
    const uint8_t bit = 1U << row;
    if (!(requested & bit)) continue;
    for (uint8_t device = 1; device <= 8; ++device) {
      const uint8_t mask = 1U << (device - 1);
      if (!(target[row] & mask) && (!(known & bit) || (closed[row] & mask)))
        if (!queueCoil(row, device, false)) return false;
    }
  }
  if (!pulse()) return false;
  for (uint8_t row = 0; row < 4; ++row)
    if (requested & (1U << row)) closed[row] = target[row];
  known |= requested;
  return true;
}

static uint8_t destinationMask(char digit) {
  return digit == '0' ? 0 : uint8_t(1U << (digit - '1'));
}

static void execute() {
  if (length == 1 && command[0] == 'I') {
    Serial.print(F("EBB4X8 3\n"));
    return;
  }
  if (length == 1 && command[0] == 'P') {
    Serial.print('P');
    Serial.print(analogRead(COIL_SENSE));
    Serial.print('\n');
    return;
  }
  if (!powerGood()) {
    known = 0;
    Serial.print(F("E4\n"));
    return;
  }
  if (length == 1 && command[0] == 'F') {
    if (!resetAll()) {
      known = 0;
      clearCoils();
      Serial.print(F("E5\n"));
    } else {
      replyState();
    }
    return;
  }
  if (length == 1 && command[0] == 'G') {
    replyState();
    return;
  }
  if (length == 1 && command[0] == 'R') {
    replyMask();
    return;
  }
  memcpy(target, closed, sizeof(target));
  uint8_t requested = 0;
  bool maskReply = false;
  if (length == 9 && command[0] == 'W') {
    for (uint8_t i = 1; i < 9; ++i) {
      if (hexValue(command[i]) < 0) {
        Serial.print(F("E3\n"));
        return;
      }
    }
    for (uint8_t row = 0; row < 4; ++row) {
      const uint8_t position = 1 + 2 * (3 - row);
      target[row] = uint8_t(hexValue(command[position]) << 4 | hexValue(command[position + 1]));
    }
    requested = 15;
    maskReply = true;
  } else if (length == 5 && command[0] == 'A') {
    for (uint8_t row = 0; row < 4; ++row) {
      if (command[row + 1] < '0' || command[row + 1] > '8') {
        Serial.print(F("E3\n"));
        return;
      }
    }
    for (uint8_t row = 0; row < 4; ++row) target[row] = destinationMask(command[row + 1]);
    requested = 15;
  } else if (length == 3 && command[0] == 'M') {
    if (command[1] < '1' || command[1] > '4' || command[2] < '0' || command[2] > '8') {
      Serial.print(F("E3\n"));
      return;
    }
    target[command[1] - '1'] = destinationMask(command[2]);
    requested = 1U << (command[1] - '1');
  } else {
    Serial.print(F("E1\n"));
    return;
  }
  if (!apply(requested)) {
    known = 0;
    clearCoils();
    Serial.print(F("E5\n"));
    return;
  }
  if (maskReply) replyMask();
  else replyState();
}

void setup() {
  digitalWrite(ENABLE_N, HIGH);
  pinMode(ENABLE_N, OUTPUT);
  digitalWrite(LATCH, LOW);
  pinMode(LATCH, OUTPUT);
  SPI.begin();
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  for (uint8_t i = 0; i < 8; ++i) SPI.transfer(0);
  digitalWrite(LATCH, HIGH);
  digitalWrite(LATCH, LOW);
  Serial.begin(500000);
  // Latching contacts retain their physical state; boot never pulses a coil.
  known = 0;
}

void loop() {
  if (!powerGood()) known = 0;
  // Discard a partial abandoned command; nothing executes without LF.
  if ((length || overflow) && millis() - lastByte > 100) {
    length = 0;
    overflow = false;
  }
  while (Serial.available()) {
    const char byte = Serial.read();
    lastByte = millis();
    if (byte == '\n') {
      if (overflow) Serial.print(F("E2\n"));
      else execute();
      length = 0;
      overflow = false;
    } else if (length < sizeof(command)) {
      command[length++] = byte;
    } else {
      overflow = true;  // Discard the WHOLE overlong line, never execute its suffix.
    }
  }
}
