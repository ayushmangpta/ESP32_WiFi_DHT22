# 🌡️ ESP32 + DHT22 Wireless Logger & Automation — Implementation Plan

> **Last updated:** 2026-12-06 19:50 IST

## Project Architecture

```
DHT22 Sensor ──OUT──→ ESP32 (GPIO 27) ──Wi-Fi──→ Home Router ──→ FastAPI Server (Windows Laptop)
                         ▲                                           │
                         │ IR Queue / Ack                            ├──→ Tapo Smart Plugs (kasa CLI)
                         └───────────────────────────────────────────┤    (Sprinkler, Heater, Humidifier, Fan)
                         ▼                                           └──→ SQLite Database (sensor_data.db)
                   IR Transmitter (GPIO 14 / D14)                         (readings, ac_ir_state, ac_ir_commands,
                   NPN 2222A (Active-HIGH, idle LOW)                       automation_settings, history logs)
                   Galanz GZ-1002B-E3 (TCL112/GZ055BE1)                       │
                                                                              ▼
                                                            Browser Dashboard (Glassmorphism Dark UI)
                                                            - Live Gauges & Dual History Charts
                                                            - 4 Tapo Plug Cards + 1 IR AC Blaster Card
                                                            - UI-Tweakable P1/P2/P3 AC & Plug Settings
                                                            - Real-time Scheduler Countdowns & Action Buttons
```

## File Structure

```
G:\ESP32_WiFi_DHT22\
├── project.md                    # Project spec
├── implementation_plan.md        # This file
├── setup_guide.md                # Step-by-step walkthrough
├── requirements.txt              # Project Python dependencies & direct install commands
├── esp32_sketch/
│   └── esp32_sketch.ino          # Arduino code for ESP32
└── server/
    ├── requirements.txt          # Server dependencies (copy)
    ├── main.py                   # FastAPI server & endpoints
    ├── config.py                 # Device registry & SQL-backed settings
    ├── database.py               # Async SQLite database setup & SQL settings tables
    ├── models.py                 # Pydantic data & settings models
    ├── sensor_data.db            # SQLite DB containing readings, history & automation_settings
    ├── automation/
    │   ├── __init__.py
    │   ├── plug_rules.py         # Environmental moving average rules
    │   └── scheduler.py          # Background periodic & timer scheduler
    ├── services/
    │   ├── smart_plug_service.py # python-kasa Tapo hardware communicator
    │   └── ir_ac_service.py      # ESP32 GPIO 14 AC IR queue & verification service
    └── templates/
        └── dashboard.html        # Real-time dashboard with Settings Panel
```

---

## Active Automation Rules (All UI-Tweakable)

| # | Device | Condition / Rule | Default Threshold | Tweakable via UI |
|---|--------|------------------|-------------------|-------------------|
| 1 | 💨 Humidifier | Turn ON if humidity is low | `< 93.0%` | ✅ `humidifier_humid_low` |
| 2 | 💨 Humidifier | Turn OFF if humidity is high | `> 96.0%` | ✅ `humidifier_humid_high` |
| 3 | 🌱 Water Sprinkler | Scheduled irrigation cycle | 5 mins ON every 2 hours | ✅ Interval & Duration |
| 4 | ❄️ AC IR (Priority 1) | Temp cooling (Fan High) | ON COOL `20°C` if `> 26.0°C`; OFF if `<= 23.0°C` | ✅ `ac_temp_high`, `ac_temp_low`, `ac_cool_target_temp` |
| 5 | ❄️ AC IR (Priority 2) | Humidity dry mode (Fan High) | ON DRY `25°C` if `> 92.0%`; OFF if `<= 89.0%` | ✅ `ac_dry_humid_high`, `ac_dry_humid_low`, `ac_dry_target_temp` |
| 6 | ❄️ AC IR (Priority 3) | Consecutive OFF fan circulation | If OFF `4h` consecutively, FAN (High) for `15m`, then OFF | ✅ `ac_fan_off_interval_hours`, `ac_fan_duration_mins` |
| 7 | 🔥 Space Heater | Turn ON if cold, latching until target | ON if `< 22.0°C`, OFF at `>= 26.0°C` | ✅ Low & High Temp |
| 8 | 🌀 Fan (Humidity) | Turn ON for exhaust if humidity high | ON for 3 mins if `> 96.0%` | ✅ Trigger % & Duration |
| 9 | 🌀 Fan (Scheduled) | Periodic air circulation | 5 mins ON every 4 hours | ✅ Interval & Duration |
| 10 | ⚡ Safety Interlock | AC (IR) and Heater mutual exclusion | Never run simultaneously | ✅ Auto-enforced |

---

## Progress Tracker

| # | Step | Status |
|---|------|--------|
| 1.1 | Verify ESP32 on COM15 | ✅ Done — COM15 confirmed |
| 1.2 | Find laptop IPv4 address | ✅ Done — **192.168.1.2** |
| 1.3 | Install Arduino CLI | ✅ Done |
| 1.4 | Install ESP32 board support & DHT library | ✅ Done |
| 2.1 | Erase ESP32 flash memory | ✅ Done |
| 2.2 | Edit Arduino sketch (Wi-Fi credentials) | ✅ Done — SSID `"WIFI"`, IP `"192.168.1.2"` |
| 2.3 | Compile & upload sketch | ✅ Done |
| 2.4 | Verify via Serial Monitor | ✅ Done — 27.70°C, 59.00% confirmed |
| 3.1 | Install Python packages | ✅ Done (`fastapi`, `uvicorn`, `aiosqlite`, `jinja2`) |
| 3.2 | Start FastAPI server | ✅ Done (`uvicorn main:app --host 0.0.0.0 --port 8000`) |
| 3.3 | Configure Windows Firewall | ✅ Done — Port 8000 allowed |
| 3.4 | Open dashboard in browser | ✅ Done — `http://localhost:8000` |
| 4.1 | Tapo Smart Plug Integration | ✅ Done — Registered Sprinkler, AC, Heater, Humidifier, Fan |
| 4.2 | Implement 8 Automation Rules | ✅ Done — Temperature, Humidity, and Timed Schedules |
| 4.3 | UI Settings Configuration Panel | ✅ Done — Live threshold tweaking & persistent SQLite table storage |
| 4.4 | Persistent SQL Tables for Automation | ✅ Done — `automation_settings`, `automation_rules`, `ac_ir_state`, `ac_ir_commands` |
| 4.5 | ESP32 GPIO 14 IR AC Blaster (Galanz GZ-1002B-E3) | ✅ Done — P1 Cool, P2 Dry, P3 4h Off Fan + Active-HIGH GPIO 14 firmware |
| 5 | Hardware Verification & Reflash | 🔲 Next: install `IRremoteESP8266`, reflash ESP32, test AC IR commands |

---

## Configuration Values

| Value | Status | Set To |
|-------|--------|--------|
| `WIFI_SSID` | ✅ Set | `"WIFI"` |
| `WIFI_PASSWORD` | ✅ Set | `"electrostatic"` |
| `SERVER_IP` | ✅ Set | `"192.168.1.2"` |
| `SERVER_PORT` | ✅ Set | `8000` |
| `DHT_PIN` | ✅ Set | GPIO27 |
| `IR_LED_PIN` | ✅ Set | GPIO14 (D14, Active-HIGH via NPN 2222A, idle LOW) |
| AC IR Protocol | ✅ Set | Galanz GZ-1002B-E3 (`IRTcl112Ac` `GZ055BE1`) |
| COM Port | ✅ Confirmed | COM15 |
| Conda Env | ✅ Confirmed | `arduino-env` |
| Humidifier Default IP | ✅ Configured | `192.168.1.17` (`TAPO_HUMIDIFIER_IP`) |
| Fan Default IP | ✅ Configured | `192.168.1.18` (`TAPO_FAN_IP`) |
