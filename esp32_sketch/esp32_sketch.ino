/*
 * ESP32 + DHT22 Wireless Sensor Logger & AC IR Blaster (Galanz GZ-1002B-E3)
 *
 * 1. Reads temperature (°C) and humidity (%) from a DHT22 sensor every 5 seconds
 *    and posts JSON to the FastAPI server.
 * 2. Polls the FastAPI server every 1.5 seconds (and checks POST /api/readings
 *    responses) for pending AC IR commands, blasts the 38 kHz Galanz GZ-1002B-E3
 *    (TCL112AC / GZ055BE1) state frame on GPIO 14, and acknowledges execution.
 *
 * WIRING:
 *   DHT22 V182 Breakout Board:
 *     +    → ESP32 3.3V (or 5V)
 *     −    → ESP32 GND
 *     OUT  → ESP32 GPIO 27 (D27)
 *
 *   IR Transmitter Circuit (Active-HIGH):
 *     IR LED (940nm) Anode  → Current-limiting resistor → ESP32 VIN (5V)
 *     IR LED (940nm) Cathode → NPN 2222A Collector
 *     NPN 2222A Base         → Base resistor → ESP32 GPIO 14 (D14)
 *     NPN 2222A Emitter      → ESP32 spare GND
 *     Logic Polarity: Active-HIGH (GPIO 14 HIGH = IR LED ON, LOW = OFF at idle)
 *
 * REQUIRED ARDUINO LIBRARIES:
 *   - DHT sensor library (Adafruit)
 *   - IRremoteESP8266 (crankyoldgit)
 */

// ─── Wi-Fi Credentials ──────────────────────────────────────
const char* WIFI_SSID     = "WIFI";
const char* WIFI_PASSWORD = "electrostatic";

// ─── Server Settings ────────────────────────────────────────
const char* SERVER_IP   = "192.168.1.2";
const int   SERVER_PORT = 8000;

// ─── Sensor & IR Pin Settings ───────────────────────────────
#define DHT_PIN    27       // GPIO 27 connected to DHT22 OUT
#define DHT_TYPE   DHT22    // Sensor type
#define IR_LED_PIN 14       // GPIO 14 (D14) connected to NPN 2222A base resistor

// Set to true only if your Galanz unit rejects standard TCL112AC timings (3000/1650us)
// and strictly requires Teknopoint timings (3600/1600us).
#define AC_USE_TEKNOPOINT_TIMINGS false

// ─── Timing ─────────────────────────────────────────────────
const unsigned long SEND_INTERVAL_MS    = 5000;  // Send DHT22 readings every 5s
const unsigned long IR_POLL_INTERVAL_MS = 1500;  // Poll IR command queue every 1.5s

// ═══════════════════════════════════════════════════════════
// INCLUDES & GLOBALS
// ═══════════════════════════════════════════════════════════

#include <WiFi.h>
#include <HTTPClient.h>
#include <DHT.h>
#include <IRremoteESP8266.h>
#include <IRsend.h>
#include <ir_Tcl.h>

DHT dht(DHT_PIN, DHT_TYPE);

// Active-HIGH (inverted = false), 38kHz carrier modulation enabled (use_modulation = true)
IRTcl112Ac ac(IR_LED_PIN, false, true);
IRsend irsend(IR_LED_PIN, false, true);

unsigned long lastSendTime   = 0;
unsigned long lastIrPollTime = 0;
long lastAckedCommandId      = -1;

// ─── Connect to Wi-Fi ───────────────────────────────────────
void connectToWiFi() {
  Serial.println();
  Serial.print("Connecting to Wi-Fi: ");
  Serial.println(WIFI_SSID);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 40) {
    delay(500);
    Serial.print(".");
    attempts++;
  }

  if (WiFi.status() == WL_CONNECTED) {
    Serial.println();
    Serial.println("╔════════════════════════════════════╗");
    Serial.println("║      ✓ Wi-Fi CONNECTED!            ║");
    Serial.print(  "║  IP Address: ");
    Serial.print(WiFi.localIP());
    Serial.println("       ║");
    Serial.print(  "║  Signal (RSSI): ");
    Serial.print(WiFi.RSSI());
    Serial.println(" dBm        ║");
    Serial.println("╚════════════════════════════════════╝");
  } else {
    Serial.println();
    Serial.println("✗ Wi-Fi connection FAILED!");
    Serial.println("  Check your SSID, password, and 2.4 GHz band.");
  }
}

// ─── Lightweight JSON Field Helpers ─────────────────────────
String extractJsonString(const String& json, const String& key) {
  String pattern = "\"" + key + "\":";
  int idx = json.indexOf(pattern);
  if (idx < 0) return "";
  int valStart = idx + pattern.length();
  while (valStart < (int)json.length() && (json[valStart] == ' ' || json[valStart] == '\"')) {
    if (json[valStart] == '\"') {
      valStart++;
      int valEnd = json.indexOf('\"', valStart);
      if (valEnd < 0) return "";
      return json.substring(valStart, valEnd);
    }
    valStart++;
  }
  return "";
}

long extractJsonLong(const String& json, const String& key, long defaultVal) {
  String pattern = "\"" + key + "\":";
  int idx = json.indexOf(pattern);
  if (idx < 0) return defaultVal;
  int valStart = idx + pattern.length();
  while (valStart < (int)json.length() && json[valStart] == ' ') valStart++;
  int valEnd = valStart;
  while (valEnd < (int)json.length() && (isDigit(json[valEnd]) || json[valEnd] == '-')) {
    valEnd++;
  }
  if (valEnd == valStart) return defaultVal;
  return json.substring(valStart, valEnd).toInt();
}

bool extractJsonBool(const String& json, const String& key, bool defaultVal) {
  String pattern = "\"" + key + "\":";
  int idx = json.indexOf(pattern);
  if (idx < 0) return defaultVal;
  int valStart = idx + pattern.length();
  while (valStart < (int)json.length() && json[valStart] == ' ') valStart++;
  if (json.substring(valStart, valStart + 4) == "true") return true;
  if (json.substring(valStart, valStart + 5) == "false") return false;
  return defaultVal;
}

uint8_t mapFanSpeed(const String& fanStr) {
  String f = fanStr;
  f.toLowerCase();
  if (f == "auto") return kTcl112AcFanAuto;
  if (f == "min" || f == "quiet") return kTcl112AcFanMin;
  if (f == "low") return kTcl112AcFanLow;
  if (f == "med" || f == "medium") return kTcl112AcFanMed;
  return kTcl112AcFanHigh;  // Default always High
}

// ─── Acknowledge Executed IR Command to Server ──────────────
void sendIrAck(long commandId, bool success, const String& mode, int temp, const String& fan) {
  if (WiFi.status() != WL_CONNECTED) return;

  String url = "http://" + String(SERVER_IP) + ":" + String(SERVER_PORT) + "/api/ac/ir/ack";
  String payload = "{\"command_id\":" + String(commandId) +
                   ",\"success\":" + String(success ? "true" : "false") +
                   ",\"mode\":\"" + mode + "\"" +
                   ",\"temp\":" + String(temp) +
                   ",\"fan\":\"" + fan + "\"}";

  HTTPClient http;
  http.begin(url);
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(3000);
  int code = http.POST(payload);
  http.end();

  Serial.print("  ✓ IR Ack sent for command #");
  Serial.print(commandId);
  Serial.print(" (HTTP ");
  Serial.print(code);
  Serial.println(")");
}

// ─── Transmit IR Frame on GPIO 14 (Galanz GZ-1002B-E3) ──────
void executeIrCommand(long commandId, bool power, const String& mode, int temp, const String& fan) {
  if (commandId <= 0 || commandId == lastAckedCommandId) {
    return;
  }

  String modeLower = mode;
  modeLower.toLowerCase();
  int clampedTemp = constrain(temp, 16, 31);

  Serial.println("─── AC IR Transmit (GPIO 14) ─────────────");
  Serial.print("  Command #");
  Serial.print(commandId);
  Serial.print(" | Power: ");
  Serial.print(power ? "ON" : "OFF");
  Serial.print(" | Mode: ");
  Serial.print(modeLower);
  Serial.print(" | Temp: ");
  Serial.print(clampedTemp);
  Serial.print(" °C | Fan: ");
  Serial.println(fan);

  // Configure Galanz / Teknopoint / TCL112AC state frame (GZ055BE1 compatible with GZ-1002B-E3)
  ac.setModel(tcl_ac_remote_model_t::GZ055BE1);

  if (!power || modeLower == "off") {
    ac.off();
  } else {
    ac.on();
    if (modeLower == "dry") {
      ac.setMode(kTcl112AcDry);
    } else if (modeLower == "fan") {
      ac.setMode(kTcl112AcFan);
    } else {
      ac.setMode(kTcl112AcCool);
    }
    ac.setTemp((float)clampedTemp);
    ac.setFan(mapFanSpeed(fan));
  }

  // Send 38kHz modulated IR burst via Active-HIGH GPIO 14
  if (AC_USE_TEKNOPOINT_TIMINGS) {
    uint8_t* rawState = ac.getRaw();
    irsend.sendTeknopoint(rawState, kTcl112AcStateLength);
  } else {
    ac.send();
  }

  // Explicitly ensure GPIO 14 is LOW at idle (Active-HIGH NPN 2222A driver OFF)
  digitalWrite(IR_LED_PIN, LOW);

  Serial.print("  IR Frame: ");
  Serial.println(ac.toString());

  lastAckedCommandId = commandId;
  sendIrAck(commandId, true, modeLower, clampedTemp, fan);
}

void parseAndHandleIrJson(const String& json) {
  if (json.indexOf("\"has_command\":true") < 0 && json.indexOf("\"has_command\": true") < 0) {
    return;
  }

  long cmdId   = extractJsonLong(json, "command_id", -1);
  bool power   = extractJsonBool(json, "power", false);
  String mode  = extractJsonString(json, "mode");
  int temp     = (int)extractJsonLong(json, "temp", 20);
  String fan   = extractJsonString(json, "fan");

  if (mode.length() == 0) mode = power ? "cool" : "off";
  if (fan.length() == 0)  fan  = "high";

  executeIrCommand(cmdId, power, mode, temp, fan);
}

// ─── Poll Pending AC IR Command ─────────────────────────────
void pollPendingIrCommand() {
  if (WiFi.status() != WL_CONNECTED) return;

  String url = "http://" + String(SERVER_IP) + ":" + String(SERVER_PORT) + "/api/ac/ir/pending";
  HTTPClient http;
  http.begin(url);
  http.setTimeout(2500);

  int httpCode = http.GET();
  if (httpCode == 200) {
    String body = http.getString();
    parseAndHandleIrJson(body);
  }
  http.end();
}

// ─── Send DHT22 Sensor Data to Server ───────────────────────
void sendDataToServer(float temperature, float humidity) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("✗ Wi-Fi not connected. Attempting to reconnect...");
    connectToWiFi();
    if (WiFi.status() != WL_CONNECTED) {
      return;
    }
  }

  String url = "http://" + String(SERVER_IP) + ":" + String(SERVER_PORT) + "/api/readings";
  String jsonPayload = "{\"temperature\":" + String(temperature, 2) +
                       ",\"humidity\":" + String(humidity, 2) + "}";

  Serial.print("Sending to: ");
  Serial.println(url);
  Serial.print("  Payload: ");
  Serial.println(jsonPayload);

  HTTPClient http;
  http.begin(url);
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(5000);

  int httpResponseCode = http.POST(jsonPayload);

  if (httpResponseCode > 0) {
    String response = http.getString();
    Serial.print("  ✓ Server response (HTTP ");
    Serial.print(httpResponseCode);
    Serial.print("): ");
    Serial.println(response);
    parseAndHandleIrJson(response);
  } else {
    Serial.print("  ✗ HTTP Error: ");
    Serial.println(httpResponseCode);
    Serial.println("    Check server IP, running status, and Windows Firewall port " + String(SERVER_PORT) + ".");
  }

  http.end();
}

// ─── SETUP ──────────────────────────────────────────────────
void setup() {
  // Force GPIO 14 LOW immediately so Active-HIGH NPN transistor keeps IR LED OFF at idle
  pinMode(IR_LED_PIN, OUTPUT);
  digitalWrite(IR_LED_PIN, LOW);

  Serial.begin(115200);
  delay(1000);

  Serial.println();
  Serial.println("═══════════════════════════════════════════════════");
  Serial.println("  ESP32 DHT22 Logger + AC IR Blaster (GPIO 14)");
  Serial.println("═══════════════════════════════════════════════════");
  Serial.print("  DHT22 on GPIO:    ");
  Serial.println(DHT_PIN);
  Serial.print("  IR LED on GPIO:   ");
  Serial.print(IR_LED_PIN);
  Serial.println(" (Active-HIGH, idle LOW)");
  Serial.print("  AC Remote Model:  Galanz GZ-1002B-E3 (GZ055BE1)");
  Serial.println();
  Serial.print("  Server target:    ");
  Serial.print(SERVER_IP);
  Serial.print(":");
  Serial.println(SERVER_PORT);
  Serial.println("═══════════════════════════════════════════════════");

  dht.begin();
  Serial.println("✓ DHT22 sensor initialized.");

  ac.begin();
  irsend.begin();
  digitalWrite(IR_LED_PIN, LOW);
  Serial.println("✓ IR transmitter initialized on GPIO 14 (idle LOW).");

  connectToWiFi();
}

// ─── LOOP ───────────────────────────────────────────────────
void loop() {
  unsigned long currentTime = millis();

  // 1. Poll for pending AC IR commands every 1.5 seconds for snappy UI response
  if (currentTime - lastIrPollTime >= IR_POLL_INTERVAL_MS) {
    lastIrPollTime = currentTime;
    pollPendingIrCommand();
  }

  // 2. Read DHT22 sensor and send reading every 5 seconds
  if (currentTime - lastSendTime >= SEND_INTERVAL_MS) {
    lastSendTime = currentTime;

    float humidity    = dht.readHumidity();
    float temperature = dht.readTemperature();

    if (isnan(humidity) || isnan(temperature)) {
      Serial.println("✗ Failed to read from DHT22 sensor!");
      Serial.println("  Check wiring: OUT→GPIO27, +→3.3V, −→GND");
      return;
    }

    Serial.println("─── Sensor Reading ───────────────────────");
    Serial.print("  Temperature: ");
    Serial.print(temperature, 2);
    Serial.println(" °C");
    Serial.print("  Humidity:    ");
    Serial.print(humidity, 2);
    Serial.println(" %");

    sendDataToServer(temperature, humidity);
    Serial.println();
  }
}
