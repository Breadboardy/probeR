// probeR firmware v1 -- GPIO connection & short scanner
//
// Flash this to your ESP32 (the E32R28T works fine). Then wire the pins
// listed in PINS[] below to the test points / pins on the board you want
// to inspect. probeR (running in your PC terminal) drives the scan and
// prints the results.
//
// HOW THE SCAN WORKS
//   For each pin, we set it as OUTPUT LOW and set every OTHER pin as
//   INPUT_PULLUP (so they idle HIGH). Any other pin that now reads LOW
//   must be electrically connected to the pin we're driving. Repeat for
//   every pin -> that gives us the full connection map.
//
// LIMITATIONS (be aware)
//   * A pin permanently tied to GND reads LOW no matter what we drive, so
//     it looks "connected to everything". probeR flags these as grounded.
//   * A pin tied to VCC always reads HIGH, so ties to VCC are invisible
//     to this method. Good enough for finding connections & shorts.
//   * Only works on UNPOWERED boards, or boards sharing this ESP32's GND.
//     Never probe a pin carrying a voltage higher than 3.3V -> it can
//     damage the ESP32.

// ---- EDIT THIS: the GPIOs you wired to the board under test ----
// These are generally-safe, free ESP32 GPIOs. Remove/add to match how
// many test points you're probing and which pins are actually free on
// your board (avoid 6-11 = flash, 34-39 = input-only, 1/3 = USB serial).
const int PINS[] = {13, 14, 25, 26, 27, 32, 33};

const int NUM_PINS = sizeof(PINS) / sizeof(PINS[0]);
const int SETTLE_US = 80;   // let the line settle before reading

// I2C bus scan pins (ESP32 defaults). Change if your board wires SDA/SCL elsewhere.
#include <Wire.h>
const int I2C_SDA = 21;
const int I2C_SCL = 22;

void allInputPullup() {
  for (int i = 0; i < NUM_PINS; i++) pinMode(PINS[i], INPUT_PULLUP);
}

void setup() {
  Serial.begin(115200);
  allInputPullup();
  delay(50);
  Serial.println("probeR-fw v1 ready");
}

void doScan() {
  Serial.println("BEGIN");
  for (int i = 0; i < NUM_PINS; i++) {
    int p = PINS[i];
    allInputPullup();
    pinMode(p, OUTPUT);
    digitalWrite(p, LOW);
    delayMicroseconds(SETTLE_US);
    Serial.print(p);                       // line starts with the driven pin
    for (int j = 0; j < NUM_PINS; j++) {
      if (j == i) continue;
      if (digitalRead(PINS[j]) == LOW) {   // sensed the drive -> connected
        Serial.print(' ');
        Serial.print(PINS[j]);
      }
    }
    Serial.println();
  }
  allInputPullup();
  Serial.println("END");
}

void loop() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd == "ID") {
    Serial.println("probeR-fw v1");
  } else if (cmd == "PINS") {
    Serial.print("PINS");
    for (int i = 0; i < NUM_PINS; i++) { Serial.print(' '); Serial.print(PINS[i]); }
    Serial.println();
  } else if (cmd == "SCAN") {
    doScan();
  } else if (cmd == "I2C") {
    // scan the I2C bus for device addresses
    Wire.begin(I2C_SDA, I2C_SCL);
    Serial.print("I2C");
    for (uint8_t a = 1; a < 127; a++) {
      Wire.beginTransmission(a);
      if (Wire.endTransmission() == 0) {
        Serial.print(' ');
        Serial.print(a);
      }
    }
    Serial.println();
  } else if (cmd == "READ") {
    // report the live logic level of every probe pin (idle = INPUT_PULLUP)
    allInputPullup();
    delayMicroseconds(SETTLE_US);
    Serial.print("READ");
    for (int i = 0; i < NUM_PINS; i++) {
      Serial.print(' ');
      Serial.print(PINS[i]);
      Serial.print(digitalRead(PINS[i]) ? "=H" : "=L");
    }
    Serial.println();
  } else if (cmd.length()) {
    Serial.println("ERR unknown");
  }
}
