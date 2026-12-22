# System Architecture

> **Status:** Step 7 Complete (Route History Storage Adapters, Analytics & Grafana Geomap Definition); Live Cloud InfluxDB/Grafana Verification Pending External Services.

## Project Objective
- **Scope:** A **portable GPS tracking system** running locally in simulation (with live HTTP/OpenStreetMap dashboard support and offline playback).
- **Schema & State Compatibility:** Existing telemetry field names (`vehicle_id`, `engine_state` / `LOCKED` / `UNLOCKED`) and simulated lock-state behavior (`SimulatedEngineController`) are retained for backward compatibility as tracker/device identifiers and simulated device-lock states.
- **Out of Scope / Pending:** Physical hardware deployment, cloud InfluxDB/Grafana verification, and external message delivery remain `[PENDING]` or excluded.

## Implemented Technology Stack
| Layer | Implementation | Notes |
| :--- | :--- | :--- |
| Language | Python 3.9.6 (standard library only) | Zero external dependencies required |
| Data Models | `dataclasses`, `enum`, `datetime` | Typed immutable records (`GPSRecord`, `TelemetrySnapshot`) |
| Simulation | `random.Random`, `math` | Spherical Earth approximation for lat/lon stepping |
| Local Display | Console/CLI renderer (`collections.deque`) | Bounded in-memory history (`max_history=50`), latest 10 shown |
| Persistence | `csv`, `pathlib.Path` (`telematics/storage.py`) | Append-mode CSV recording + header compatibility & read validation |
| Visualization | Standalone HTML + embedded SVG/JS/CSS (`telematics/visualizer.py`) | 100% offline fleet route map with vehicle selector, per-vehicle SVG projection, interactive playback (`0.5×`/`1×`/`2×`), and responsive layout |
| Testing | `unittest` + Node.js DOM harness | 23 unit tests covering validation, state machine, simulator, display, CSV, interactive playback, and fleet switching |

## Component Diagram
```mermaid
flowchart LR
    A["GPSSimulator (telematics/simulator.py)"] -->|"raw dict payload"| B["parse_and_validate_gps (telematics/validator.py)"]
    C["SimulatedEngineController (telematics/engine_control.py)"] -->|"EngineState (LOCKED / UNLOCKED)"| A
    B -->|"validated GPSRecord"| D["LocalTelemetryDisplay (telematics/display.py)"]
    C -->|"EngineState"| D
    B -->|"TelemetrySnapshot"| F["CSVTelemetryWriter (telematics/storage.py)"]
    C -->|"EngineState"| F
    D -->|"formatted console view"| E["Local CLI Output (telematics/main.py)"]
    F -->|"optional --output-file"| G["Local CSV File"]
    G -->|"--visualize-csv"| H["read_telemetry_csv (telematics/storage.py)"]
    H -->|"validated snapshots"| I["generate_route_html (telematics/visualizer.py)"]
    I -->|"standalone offline report"| J["HTML + Embedded SVG"]
```

## Key Design Decisions
- **Pure Simulation & Isolation:** `SimulatedEngineController` operates strictly in memory with an explicit audit log (`StateTransitionEvent`) and no hardware bindings.
- **Strict Validation Boundary:** All raw payloads pass through `parse_and_validate_gps` before entering the display/history store, ensuring invalid coordinates, naive/malformed timestamps, or negative speeds are rejected early.
- **Standard-Library Portability:** Using `unittest` and Python's standard library allows immediate execution without virtual environment or third-party package setup.

---

## Proposed Next-Phase Architecture (ESP32 + Connected Vehicle Monitoring)

> **Safety Constraint:** Ignition/engine lock-unlock state changes remain **strictly simulated** in software (`SimulatedEngineController` / ESP32 status LED or log). **Do not connect to physical ignition circuits or vehicle relays.**

### Implemented vs. Proposed Architecture Diagram
```mermaid
flowchart LR
    subgraph ProposedEdge ["[Proposed] Edge Node (ESP32 - Simulated Ignition Only)"]
        GPS["[Proposed] GPS Receiver (UART NMEA)"] -->|"NMEA / coords"| ESP["[Proposed] ESP32 Firmware"]
        CON["[Proposed] Wi-Fi / MQTT / HTTP Transport"]
        ESP --> CON
    end

    subgraph ImplementedLocal ["[Implemented] Local Simulation, Ingestion & Monitoring"]
        SIM["[Implemented] GPSSimulator (telematics/simulator.py)"] -->|"raw dict / JSON"| ING["[Implemented] ingest_telemetry_json (telematics/monitoring.py)"]
        NMEA["[Implemented] NMEA Parser (telematics/nmea.py)"] -->|"parsed dict"| ING
        CON -.->|"future JSON stream"| ING
        ING -->|"calls"| VAL["[Implemented] parse_and_validate_gps (telematics/validator.py)"]
        ENG["[Implemented] SimulatedEngineController (telematics/engine_control.py)"] -->|"EngineState (LOCKED / UNLOCKED)"| SIM
        VAL -->|"TelemetrySnapshot"| MON["[Implemented] VehicleMonitor & AlertEngine (telematics/monitoring.py)"]
        MON -->|"per-vehicle state & alerts"| DISP["[Implemented] LocalTelemetryDisplay (telematics/display.py)"]
        MON -->|"validated snapshot"| STO["[Implemented] CSVTelemetryWriter (telematics/storage.py)"]
        STO -->|"CSV"| VIS["[Implemented] Fleet HTML/SVG Playback (telematics/visualizer.py)"]
        ADP["[Implemented] Storage Adapters & InfluxDB v2.x (telematics/adapters.py)"] -->|"query_history (UTC range)"| ANA["[Implemented] Haversine Route Analytics (telematics/analytics.py)"]
        ADP -.->|"live InfluxDB 2.x + Grafana Geomap [Pending Cloud]"| GRAF["[Prepared JSON] dashboards/grafana_geomap_dashboard.json"]
    end
```

### 1. Proposed Components
- **ESP32 Edge Node:** Reads NMEA sentences over UART from a GPS module (or runs local mock coordinates when indoors), formats JSON telemetry payloads, maintains a **simulated** ignition lock/unlock flag (represented only in memory / optional status LED, never wired to vehicle ignition), and publishes updates over Wi-Fi.
- **GPS Component:** UART GPS receiver (e.g., NEO-6M / NEO-8M) providing UTC timestamp, latitude, longitude, speed, and fix quality; falls back to `GPSSimulator` during bench testing without satellite lock.
- **Connectivity Layer:** Transport bridge (MQTT over TLS or HTTP POST/WebSocket, TBD) delivering JSON telemetry from the ESP32 (or local simulator) to the Python ingestion service, plus simulated lock/unlock command dispatch.
- **Dashboard Component:** Live monitoring view displaying real-time fleet positions, latest update history, **simulated** ignition state indicator + lock/unlock trigger, active alerts, and offline route export.
- **Alert Component:** Evaluates incoming `TelemetrySnapshot` records against configurable rules (e.g., overspeed threshold, movement detected while simulated state is `LOCKED`, stale/lost GPS signal) and emits structured alert events to the dashboard/log.

### 2. Reusable Existing Python Modules
| Existing Module | Reuse Role in Next Phase |
| :--- | :--- |
| `telematics/models.py` | Reuse `EngineState`, `GPSRecord`, and `TelemetrySnapshot` (extend optionally for `gps_fix` / `alerts`). |
| `telematics/validator.py` | Reuse `parse_and_validate_gps()` as the strict ingestion boundary for ESP32 JSON payloads. |
| `telematics/engine_control.py` | Reuse `SimulatedEngineController` for software-only ignition state transitions and audit history. |
| `telematics/storage.py` | Reuse `CSVTelemetryWriter` and `read_telemetry_csv()` for local persistence and header validation. |
| `telematics/visualizer.py` | Reuse `generate_route_html()` and `group_snapshots_by_vehicle()` for offline fleet route playback. |
| `telematics/simulator.py` | Reuse `GPSSimulator` as a software-only stand-in when ESP32 hardware is unavailable. |
| `telematics/display.py` | Reuse `LocalTelemetryDisplay` for terminal-based local diagnostics. |

### 3. Simulated Telemetry Format & Dashboard Requirements
- **Proposed JSON Telemetry Payload (ESP32 / Simulator -> Ingestion):**
  ```json
  {
    "vehicle_id": "VEH-ESP32-01",
    "timestamp": "2026-12-20T15:30:00Z",
    "latitude": 12.971600,
    "longitude": 77.594600,
    "speed_kmh": 41.25,
    "ignition_state": "UNLOCKED",
    "gps_fix": true,
    "source": "esp32_sim"
  }
  ```
- **Dashboard Requirements:**
  - Live per-vehicle status (vehicle ID, UTC timestamp, coordinates, speed, `gps_fix`, **simulated** ignition state).
  - Multi-vehicle selector and route visualization (reusing SVG projection + playback).
  - Real-time alert feed (overspeed, tamper/movement-while-locked, signal timeout).
  - Simulated lock/unlock control button with audit log (strictly software state, no physical circuit actuation).
  - Local CSV export compatible with `telematics/storage.py`.

### 4. Step 2 Hardware Selection, Dependencies & Unresolved Decisions
> **Safety Constraint:** Ignition status (`LOCKED` / `UNLOCKED`) remains **strictly simulated** in software or via a low-voltage breadboard status LED. **No** relays, transistor drivers, or physical vehicle ignition circuits are connected.

| Component | Purpose | Requirement | Bench-Testing Dependencies |
| :--- | :--- | :--- | :--- |
| **ESP32 Dev Board** (e.g., ESP32-WROOM-32) | Edge controller: reads GPS NMEA/mock data, formats JSON telemetry, tracks simulated ignition state, and transmits over Wi-Fi | **Required** (for hardware phase) | USB data cable, host USB-to-UART driver (CP2102/CH340), Arduino/ESP-IDF/MicroPython toolchain, 2.4 GHz Wi-Fi AP |
| **UART GPS Module** (e.g., u-blox NEO-6M / NEO-8M) + Antenna | Provides live UTC timestamp, latitude, longitude, speed, and fix status over UART | **Required** (for live RF GPS; software `GPSSimulator` used indoors) | 3.3V/5V breadboard power, jumper wires (TX/RX/GND/VCC), clear sky/window view for satellite lock |
| **USB-to-UART Cable & 5V/3.3V Bench Supply** | Flashes firmware, powers ESP32/GPS safely on the bench, and provides serial debug logs | **Required** | Host computer USB port or regulated 5V bench supply; common ground across modules |
| **Breadboard & Jumper Wires** | Non-invasive prototyping interconnections for UART and optional LED | **Required** (for bench assembly) | Standard 400/830-tie breadboard and male-to-female/male-to-male jumpers |
| **Status LED + Current-Limiting Resistor** (e.g., 220–330 Ω) | Visualizes **simulated** ignition state (`LOCKED` = ON/RED, `UNLOCKED` = OFF/GREEN) without touching vehicle circuits | **Optional** (software-only state if omitted) | Available ESP32 GPIO pin, 220–330 Ω resistor, breadboard |
| **Optional Buzzer / Alert LED** | Local audible/visual indicator for `OVERSPEED` or `MOVEMENT_WHILE_LOCKED` alerts | **Optional** | Spare GPIO pin and 3.3V-compatible piezo buzzer or LED + resistor |

#### Unresolved Hardware Decisions (Before Firmware Implementation)
1. **ESP32 Board & Pinout:** Exact dev board variant (30-pin vs. 38-pin, CP2102 vs. CH340 USB bridge) and UART2 GPIO pin assignment (`GPIO16`/`GPIO17` vs. custom pins).
2. **GPS Module & Baud Rate:** Exact receiver (NEO-6M vs. NEO-8M), default UART baud rate (`9600` vs. `115200`), and publish cadence (`1 Hz` vs. `0.2 Hz`).
3. **Indoor Bench Fallback:** Whether firmware will include a compile-time/serial toggle for mock NMEA/JSON coordinates when indoor satellite fix is unavailable.
4. **Connectivity Protocol & Security:** MQTT (local Mosquitto vs. cloud broker) vs. local HTTP POST/WebSocket, plus TLS/token credentials.
5. **Power & Offline Buffering:** USB-only bench power vs. battery/buck converter, and whether the ESP32 buffers unsent telemetry in RAM/SPIFFS during Wi-Fi dropouts.

### 5. Step 3 — Isolated ESP32 & GPS Bench Demonstration (Planned)
> **Strict Isolation Policy:** Ignition state (`LOCKED` / `UNLOCKED`) remains **software-only** inside the ESP32 and Python `SimulatedEngineController`. Physical vehicle ignition wiring, relays, MOSFET/transistor drivers, and CAN-bus/OBD-II connections are **explicitly excluded**.

- **Bench Setup & Data Flow:**
  - An isolated ESP32 development board (`[PENDING CONFIRMATION]` — exact variant TBD) connects over UART to a GPS receiver (`[PENDING CONFIRMATION]` — exact module TBD, e.g., NEO-6M or NEO-8M) on a breadboard powered via USB.
  - When indoors without satellite lock, the ESP32 uses a software/serial mock NMEA or JSON fallback so bench testing remains deterministic.
  - Validated `$GPRMC`/`$GNRMC` NMEA sentences (or JSON payloads) are forwarded to the host Python pipeline (`telematics/nmea.py` -> `ingest_telemetry_json()` -> `VehicleMonitor` -> `LocalTelemetryDisplay` / `CSVTelemetryWriter`).
- **LED & Buzzer Indications for Simulated Alerts:**
  - **Simulated Ignition Status LED (Optional):** Indicates software-only state (`LOCKED` = solid ON, `UNLOCKED` = OFF) with no connection to any vehicle circuit.
  - **Alert LED / 3.3V Piezo Buzzer (Optional):** Driven solely by simulated alert states reported by `VehicleMonitor` / ESP32 logic:
    - `OVERSPEED`: Fast blink / intermittent short beep pattern.
    - `MOVEMENT_WHILE_LOCKED`: Continuous rapid blink / continuous tone while simulated state is `LOCKED` and speed or coordinate delta exceeds tolerance.
    - `STALE_TELEMETRY`: Slow heartbeat blink / double-chirp when GPS fix or telemetry updates time out beyond `stale_after_seconds`.
- **Pending Hardware Confirmations for Step 3:**
  1. Exact ESP32 board variant (e.g., ESP32-WROOM-32 30-pin vs. 38-pin, USB bridge chip) and GPIO pin assignments for UART, status LED, and alert LED/buzzer.
  2. Exact GPS module variant (e.g., u-blox NEO-6M vs. NEO-8M), UART baud rate, and antenna type.
  3. Host link mode for the bench demo (USB serial bridge vs. local LAN Wi-Fi HTTP/MQTT).

### 6. Isolated ESP32/GPS Bench Acceptance Checklist (Pending Hardware)
> **Safety Gate:** Physical vehicle ignition connections, relays, transistor drivers, and CAN-bus/OBD-II wiring remain **strictly excluded**.

| Check Area | Acceptance Criterion | Verification Status |
| :--- | :--- | :--- |
| **Hardware Identification** | Confirm exact ESP32 board model, USB-UART bridge, GPS receiver model, antenna, and GPIO pinout on breadboard | `[PENDING]` |
| **Physical Isolation** | Confirm bench power is USB/regulated 5V/3.3V only, with zero connection to vehicle ignition circuits | `[PENDING]` |
| **GPS Fix & Checksum** | Valid `$GPRMC`/`$GNRMC` (`status='A'`) passes XOR `*HH` checksum and `telematics/nmea.py` parsing; void fix (`status='V'`) is rejected cleanly as `NMEAMissingFixError` | `[PENDING]` |
| **UTC Timestamp Behavior** | NMEA UTC `hhmmss[.sss]` + `ddmmyy` converts accurately to UTC ISO-8601 (`+00:00`) and evaluates `STALE_TELEMETRY` consistently against host clock | `[PENDING]` |
| **Mock-Data Fallback** | When indoors without satellite lock, ESP32/bench harness switches cleanly to deterministic mock NMEA/JSON (`source: "esp32_sim"`) | `[PENDING]` |
| **Simulated Ignition LED** | Optional breadboard status LED reflects software-only `LOCKED`/`UNLOCKED` state (`SimulatedEngineController`) | `[PENDING]` |
| **Simulated Alert LED / Buzzer** | Optional alert LED/3.3V buzzer distinguishes `OVERSPEED`, `MOVEMENT_WHILE_LOCKED`, and `STALE_TELEMETRY` patterns | `[PENDING]` |
| **End-to-End Pipeline** | Bench stream ingests into `VehicleMonitor`, updates `LocalTelemetryDisplay`, exports CSV (`CSVTelemetryWriter`), and renders in `visualizer.py` | `[PENDING]` |

#### Confirmed Bench Hardware Inventory
> **Inventory Source Checked:** Workspace `/Users/chaitanya/Desktop/IIP/IOT/Project 2` and conversation history. No hardware inventory file or physical component list has been supplied yet. Physical vehicle ignition circuits remain excluded.

| Inventory Item | Confirmed Model / Spec | Status |
| :--- | :--- | :--- |
| **ESP32 Development Board** | Not yet specified | `[PENDING]` |
| **GPS Receiver Module & Antenna** | Not yet specified | `[PENDING]` |
| **Bench Power Supply & USB Cable** | Not yet specified | `[PENDING]` |
| **Optional Alert Components** (Status LED, Resistors, 3.3V Buzzer) | Not yet specified | `[PENDING]` |

### 7. Step 9 — Portable Enclosure, Power & GPS Reception Plan (Planning Only)
> **Scope Update:** Updated from automotive deployment to a **portable GPS tracker/device** form factor. Automotive vehicle installation, 12V/24V vehicle power taps, ignition wiring, and physical relay actuation are **removed from the deployment plan**.

- **Portable Enclosure Requirements (`[PENDING]` Component Selection):**
  - Compact, non-conductive handheld/pocket enclosure housing the ESP32 tracker, GPS receiver/antenna, and optional status/alert LEDs.
  - **Dimensions, Ventilation & Strain Relief:** `[PENDING]` final board/battery selection (must provide passive thermal clearance for the ESP32 Wi-Fi radio and strain relief for USB charging/data cables).
  - **Environmental Protection:** Splash/dust-resistant seam or gasket design suitable for portable outdoor carry (`[PENDING]` enclosure selection).
- **Portable Power Requirements (`[PENDING]` Hardware Confirmation):**
  - **Bench / Portable USB Power:** 5V regulated USB power bank or host USB port for bench and portable field testing.
  - **Battery Integration (Optional):** `[PENDING]` LiPo/LiFePO4 cell sizing with dedicated BMS/over-charge/over-discharge/thermal protection and low-power deep-sleep duty cycling to extend portable runtime.
- **GPS Reception Requirements:**
  - **Antenna & Sky View:** Ceramic/active GPS antenna oriented unobstructed toward the sky and isolated from RF-shielding metal or high-current battery traces.
  - **Cold/Warm Start & Indoor Fallback:** Allow clear-sky acquisition on startup; when indoors without satellite lock (`status='V'`), reject void fixes via `NMEAMissingFixError` or switch to the simulated mock telemetry fallback.
