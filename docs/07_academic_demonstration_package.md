# Academic Demonstration Package

> **Status:** Final Academic Handover Package (Local Simulation Accepted; Physical Deployment Pending).

## 1. Project Overview
This package consolidates the setup instructions, system architecture, live demonstration sequence, observed verification results, and explicit limitations for the **Portable GPS Tracking System** in `/Users/chaitanya/Desktop/IIP/IOT/Project 2`. All current capabilities run **100% locally in simulation** (with `vehicle_id` and `engine_state` retained for telemetry compatibility); physical portable hardware deployment and cloud services are marked **`[PENDING]`**.

---

## 2. Setup Commands

- **Prerequisites:** Python 3.9+ (uses Python standard library only; no `pip install` required).
- **Optional:** Node.js (used automatically by `tests/test_telematics.py` to execute the embedded HTML/JS playback and fleet-switching harness).

```bash
cd "/Users/chaitanya/Desktop/IIP/IOT/Project 2"
python3 --version
```

---

## 3. System Architecture Diagram

```mermaid
flowchart LR
    subgraph PendingExternal ["[PENDING] Physical & Cloud Deployment"]
        ESP["[PENDING] ESP32 + UART GPS Hardware"]
        CLD["[PENDING] InfluxDB 2.x & Grafana Cloud"]
        EXT["[EXCLUDED] External SMS/Email & Physical Ignition Relays"]
    end

    subgraph ImplementedLocal ["[Implemented] Local Simulated Telematics Pipeline"]
        SIM["GPSSimulator (telematics/simulator.py)"] -->|"raw dict / JSON"| ING["ingest_telemetry_json (telematics/monitoring.py)"]
        NMEA["Offline NMEA Parser (telematics/nmea.py)"] -->|"parsed RMC dict"| ING
        ENG["SimulatedEngineController (telematics/engine_control.py)"] -->|"LOCKED / UNLOCKED (Simulated)"| SIM
        ING -->|"parse_and_validate_gps"| MON["VehicleMonitor & Geofence (telematics/monitoring.py)"]
        MON -->|"AlertEvents"| NOTIF["SimulatedNotifier (telematics/notifications.py)"]
        MON -->|"state & alerts"| DISP["LocalTelemetryDisplay (telematics/display.py)"]
        NOTIF -->|"notification history"| DISP
        MON -->|"TelemetrySnapshot"| STO["CSVTelemetryWriter (telematics/storage.py)"]
        STO -->|"CSV"| VIS["Offline Fleet HTML/SVG Playback (telematics/visualizer.py)"]
        STO -->|"CSVAdapter"| ANA["Haversine Route Analytics (telematics/analytics.py)"]
        ACC["Local Acceptance Suite (telematics/acceptance.py)"] -->|"Pass/Fail Report"| RPT["data/acceptance_report.md"]
    end

    ESP -.->|"future bench link"| ING
    ANA -.->|"Grafana JSON prepared"| CLD
```

---

## 4. Demonstration Sequence

Run all commands from `/Users/chaitanya/Desktop/IIP/IOT/Project 2`:

### Step A — Verify Full Automated Test Suite
```bash
python3 -m unittest discover -s tests -v
```
- **Expected Result:** `Ran 51 tests ... OK` (`51 passed, 0 failed, 0 skipped`).

### Step B — Live Console Dashboard & Single-Vehicle CSV Recording
```bash
python3 -m telematics.main --steps 12 --interval 0.2 --lock-at 5 --unlock-at 9 --output-file data/demo_telemetry.csv --clear
```
- **Demonstrates:** Simulated GPS stepping, `UNLOCKED` -> `LOCKED` (`0.00 km/h` stationary) -> `UNLOCKED` transitions, latest 10 updates table, active alerts, and CSV persistence.

### Step C — Reproducible 3-Vehicle Fleet Demo & Offline HTML/SVG Playback
```bash
python3 -m telematics.main --demo-fleet
open data/fleet_telemetry.html
```
- **Demonstrates:** Manifest-protected 3-vehicle CSV (`data/fleet_telemetry.csv`) and standalone offline HTML dashboard (`data/fleet_telemetry.html`) with `#vehicle-select`, playback speed gauge, active alert banner with evaluation timestamp, and `Play`/`Pause`/`Reset`/`0.5×`/`1×`/`2×`/slider controls.

### Step D — Stale-Telemetry Timeout & Deduplicated Notification Demo
```bash
python3 -m telematics.main --demo-stale --interval 0.2 --clear
```
- **Demonstrates:** Shared simulation clock pausing telemetry for 7 ticks, triggering `STALE_TELEMETRY` after `5.0s`, emitting a single deduplicated `SIMULATED_DELIVERED` notification, and clearing the alert on resumption.

### Step E — Offline GPS NMEA-0183 Parsing & Haversine Geofence Monitoring
```bash
python3 -m telematics.main --nmea-file data/sample_nmea.nmea --geofence-lat 12.9716 --geofence-lon 77.5946 --geofence-radius-m 200 --overspeed-kmh 80
```
- **Demonstrates:** `$GPRMC`/`$GNRMC` XOR checksum verification, knots-to-km/h conversion, `GEOFENCE_EXIT` (200 m default radius), and `OVERSPEED` alert + notification history.

### Step F — Route History Analytics
```bash
python3 -m telematics.main --analyze-csv data/demo_telemetry.csv --vehicle-id VEH-001 --max-interval-seconds 300
```
- **Demonstrates:** Total Haversine distance (`m`/`km`), time-weighted average speed (`km/h`), and idle time (`s`), excluding intervals `> 300s` and duplicate timestamps.

### Step G — Local Acceptance Suite & Pass/Fail Report
```bash
python3 -m telematics.main --run-acceptance --report-file data/acceptance_report.md
```
- **Demonstrates:** Synchronized position/speed error checks (with explicit `N/A (ref=0.0)` handling), geofence exit/return, simulated locked-state movement, stale detection, and notification deduplication (`5/5` checks `PASS` in `data/acceptance_report.md`).

---

## 5. Observed Verification Results

| Verification Check | Observed Result |
| :--- | :--- |
| `python3 -m unittest discover -s tests -v` | **51 passed, 0 failed, 0 skipped** (`0.294s`) |
| `python3 -m telematics.main --run-acceptance` | **5/5 checks PASS** -> `data/acceptance_report.md` |
| `python3 -m telematics.main --demo-fleet` | Fresh 3-vehicle CSV (`20` lines) + `data/fleet_telemetry.html` (`25K`) |
| `python3 -m telematics.main --analyze-csv data/demo_telemetry.csv --vehicle-id VEH-001` | Distance, time-weighted avg speed, and idle time computed cleanly |
| Headless Chrome (`--headless --dump-dom` & screenshots) | Verified desktop, `390×844` narrow layout, single-point, and 3-vehicle fleet HTML rendering |

---

## 6. Documented Limitations & Pending Physical Deployment

- **Physical Deployment (`[PENDING]`):** No ESP32 tracker board, UART GPS receiver, portable enclosure, or USB/battery power supply has been confirmed or tested; all hardware items in `docs/01_architecture.md` Sections 6–7 remain `[PENDING]`.
- **Portable Power & GPS Reception (`[PENDING]`):** Portable 5V USB power bank / LiPo BMS sizing, compact enclosure strain relief, and outdoor clear-sky GPS antenna validation remain pending hardware confirmation.
- **Simulated Device State (`[EXCLUDED]`):** Device lock/unlock (`LOCKED`/`UNLOCKED`) remains strictly simulated in software; physical relay actuation and external wiring are excluded.
- **Synthetic Accuracy Limitation:** Local acceptance checks use synthetic/recorded routes and **do not establish physical GPS hardware accuracy**.
- **Cloud & External Services (`[PENDING / EXCLUDED]`):** InfluxDB v2.x (`dashboards/grafana_geomap_dashboard.json`) was tested only with an offline HTTP stub; live InfluxDB/Grafana deployment and external SMS/email/push notifications remain unverified/excluded.
- **Visualization & Browser Scope:** Offline SVG maps use min/max planar scaling without map tiles; live attached Chrome DevTools click-streaming was unavailable (`DevToolsActivePort` not enabled) and was replaced by headless Chrome DOM/screenshot checks + Node.js JS/DOM harness tests.

## 7. Comparing Recorded GPS Measurements

When bench measurements and an independent reference are available, export each to the existing telemetry CSV format. Use the same vehicle ID and matching UTC timestamps in both files. The comparison rejects duplicate or unmatched timestamps rather than silently pairing unrelated readings. Align samples before exporting if the devices use different clocks or sampling rates.

```bash
python3 -m telematics.compare_routes observed.csv reference.csv --vehicle-id VEH-001
```

The command prints a Markdown report. Exit code `0` means all samples met the thresholds, `1` means at least one failed, and `2` indicates invalid input. Thresholds can be set with `--max-position-error-m`, `--max-abs-speed-error-kmh`, and `--max-speed-error-pct`. Zero reference speed uses the absolute speed threshold only.

The result measures agreement with the supplied reference. Physical accuracy depends on the reference quality and time alignment. No physical measurements have been supplied or verified yet.
