# Portable GPS Tracking and Fleet Telematics System

A self-contained, local-first portable GPS tracking, monitoring, and fleet visualization platform built with Python's standard library. It simulates and ingests GPS tracker telemetry, parses offline NMEA-0183 logs, enforces strict coordinate and timestamp validation, monitors real-time alerts (overspeed, stale telemetry, geofence exit, and movement while locked), serves a live OpenStreetMap web dashboard, persists telemetry to CSV, and generates interactive HTML route playback reports.

All device lock/unlock controls (`LOCKED` / `UNLOCKED`) are software-simulated for safe bench demonstration and testing. No physical vehicle ignition circuits or external messaging gateways are connected.

Detailed technical documentation is available in [`docs/README.md`](./docs/README.md).

---

## Key Capabilities

- **Live Web & OpenStreetMap Dashboard (`telematics/server.py`):** Serves a real-time HTTP dashboard (`http://127.0.0.1:8085/`) with Leaflet/OpenStreetMap street mapping, live speed and coordinate updates, nearby police station lookup for Chhatrapati Sambhajinagar, JSON/NMEA ingestion endpoints, and simulated lock/unlock controls.
- **Road-Aligned Fleet Playback (`telematics/visualizer.py`):** Generates standalone HTML reports with OpenStreetMap routes, start/destination markers, cumulative traveled distance, speed gauge, alert banner, vehicle selector, and interactive playback (`0.5x`, `1x`, `2x`, timeline slider). Automatically falls back to an embedded offline SVG map when internet map tiles are unavailable.
- **Strict Telemetry Validation (`telematics/validator.py`):** Validates ISO-8601 UTC timestamps, finite WGS-84 coordinates (`[-90, 90]` latitude, `[-180, 180]` longitude), non-negative speed, and non-empty device identifiers.
- **NMEA-0183 Offline Parser (`telematics/nmea.py`):** Parses recorded `$*RMC` sentences with checksum verification, explicit missing-fix and missing-speed handling, and direct integration with the monitoring pipeline.
- **Real-Time Rule Engine & Alerts (`telematics/monitoring.py`, `telematics/notifications.py`):** Tracks per-device state independently and evaluates `OVERSPEED`, `STALE_TELEMETRY`, `MOVEMENT_WHILE_LOCKED`, and Haversine `GEOFENCE_EXIT` alerts with edge-triggered notification deduplication.
- **Route Analytics & Acceptance Testing (`telematics/analytics.py`, `telematics/acceptance.py`):** Computes Haversine distance, time-weighted average speed, and idle time across CSV or storage adapters (including an InfluxDB v2.x adapter and Grafana Geomap template), and runs deterministic local acceptance checks.

---

## System Architecture

```mermaid
flowchart LR
    A["GPSSimulator / Live HTTP / NMEA"] -->|"raw payload"| B["parse_and_validate_gps (validator.py)"]
    C["SimulatedEngineController (engine_control.py)"] -->|"LOCKED / UNLOCKED"| A
    B -->|"GPSRecord"| D["VehicleMonitor & Notifier (monitoring.py, notifications.py)"]
    B -->|"TelemetrySnapshot"| E["CSVTelemetryWriter & Adapters (storage.py, adapters.py)"]
    D -->|"alerts & state"| F["Live Web / Console Dashboard (server.py, display.py)"]
    E -->|"validated CSV"| G["Route Analytics & Playback (analytics.py, visualizer.py)"]
    G -->|"standalone report"| H["HTML + OpenStreetMap / Offline SVG"]
```

### Module Overview

| Module | Responsibility |
| :--- | :--- |
| `telematics/models.py` | Core data models: `EngineState` (`UNLOCKED`, `LOCKED`), `GPSRecord`, `TelemetrySnapshot` |
| `telematics/simulator.py` | `GPSSimulator` generating deterministic/simulated `vehicle_id`, UTC `timestamp`, coordinates, and speed |
| `telematics/validator.py` | `parse_and_validate_gps` and `ValidationError` for strict payload and range validation |
| `telematics/engine_control.py` | `SimulatedEngineController` and `InvalidStateTransitionError` for in-memory lock/unlock transitions |
| `telematics/display.py` | `LocalTelemetryDisplay` terminal dashboard showing latest telemetry, alerts, and recent history |
| `telematics/server.py` | Local HTTP server (`/api/state`, `/api/telemetry`, `/api/nmea`, `/api/engine`, `/api/sim/toggle`) |
| `telematics/storage.py` | `CSVTelemetryWriter` and `read_telemetry_csv` with header compatibility and encoding checks |
| `telematics/visualizer.py` | `generate_route_html` and `visualize_csv_to_html` for fleet OpenStreetMap/SVG playback reports |
| `telematics/nmea.py` | Offline NMEA-0183 `$*RMC` parser (`parse_rmc_to_telemetry`, `load_nmea_file`) |
| `telematics/monitoring.py` | `VehicleMonitor`, `GeofenceConfig` (Haversine), `AlertType`, `ingest_telemetry_json` |
| `telematics/notifications.py` | `SimulatedNotifier` and `format_alert_notification` with alert deduplication |
| `telematics/adapters.py` | `TelemetryStorageAdapter`, `InMemoryTelemetryAdapter`, `CSVTelemetryAdapter`, `InfluxDBTelemetryAdapter` (v2.x) |
| `telematics/analytics.py` | `RouteAnalytics`, `compute_route_analytics`, `query_and_analyze_route` |
| `telematics/acceptance.py` | Local acceptance suite (`run_local_acceptance_suite`, `evaluate_synchronized_samples`) |
| `telematics/compare_routes.py` | CLI utility to compare observed and reference telemetry CSVs against error thresholds |
| `telematics/main.py` | Main CLI entry point (`--demo-fleet`, `--demo-stale`, `--nmea-file`, `--analyze-csv`, `--run-acceptance`) |

---

## Technology Stack

- **Language:** Python 3.9+ (standard library only; zero external `pip` dependencies)
- **Web Mapping:** Leaflet 1.9.4 + OpenStreetMap tiles (with automatic offline SVG fallback)
- **Storage & Visualization Integrations:** Local CSV, InfluxDB v2.x Line Protocol / Flux adapter, Grafana Geomap dashboard JSON (`dashboards/grafana_geomap_dashboard.json`)
- **Testing:** Python `unittest` (53 unit and integration tests) + optional Node.js DOM verification for embedded playback scripts

---

## Screenshots

Place project screenshots inside the [`images/`](./images) directory using the filenames below to display them automatically on GitHub:

### Live GPS Dashboard
![Live GPS Dashboard](images/live_dashboard.png)

### Fleet Route Playback (OpenStreetMap & Offline Fallback)
![Fleet Route Playback](images/fleet_playback.png)

### Terminal Telemetry & Alert Console
![Terminal Telemetry Console](images/console_dashboard.png)

---

## Setup & Environment Configuration

1. **Prerequisites:** Python 3.9 or higher. (Optional: Node.js for running the embedded browser-script DOM tests.)
2. **Clone the repository:**
   ```bash
   git clone https://github.com/<your-username>/<your-repo-name>.git
   cd <your-repo-name>
   ```
3. **Environment Variables (Optional):**
   No hardcoded credentials exist in this repository. If you later connect an InfluxDB v2.x instance, copy `.env.example` to `.env` and fill in your local values (`.env` is excluded by `.gitignore` and is never committed):
   ```bash
   cp .env.example .env
   ```

---

## Quick Start & Launch Commands

Run all commands from the project root directory.

### 1. Run the Full Test Suite
```bash
python3 -m unittest discover -s tests -v
```

### 2. Start the Live Online GPS Web Dashboard
```bash
python3 -m telematics.server --host 127.0.0.1 --port 8085
```
Then open `http://127.0.0.1:8085/` in your browser.

### 3. Generate the Reproducible 3-Vehicle Road-Aligned Fleet Report
```bash
python3 -m telematics.main --demo-fleet --overwrite
open data/fleet_telemetry.html
```
(Subsequent runs without `--overwrite` succeed cleanly when generated files are unmodified.)

### 4. Additional CLI Demonstrations
```bash
# Live console dashboard + single-vehicle CSV recording (12 steps)
python3 -m telematics.main --steps 12 --interval 0.2 --lock-at 5 --unlock-at 9 --output-file data/demo_telemetry.csv --clear

# Stale telemetry alert demonstration (pauses telemetry, triggers STALE_TELEMETRY, resumes and clears)
python3 -m telematics.main --demo-stale --interval 0.2 --clear

# Parse an offline GPS NMEA file into local monitoring and alerts
python3 -m telematics.main --nmea-file data/sample_nmea.nmea --overspeed-kmh 80

# Run local geofence monitoring (default radius: 200 m) on NMEA telemetry
python3 -m telematics.main --nmea-file data/sample_nmea.nmea --geofence-lat 12.9716 --geofence-lon 77.5946 --geofence-radius-m 200

# Compute route analytics (Haversine distance, time-weighted average speed, idle time)
python3 -m telematics.main --analyze-csv data/demo_telemetry.csv --vehicle-id VEH-001 --max-interval-seconds 300

# Run the local simulated acceptance test suite and generate pass/fail report
python3 -m telematics.main --run-acceptance --report-file data/acceptance_report.md
```

---

## Project Structure

```text
.
├── dashboards/                  # Grafana Geomap dashboard JSON definition
├── data/                        # Sample NMEA logs, demo CSVs, HTML reports, acceptance report
├── docs/                        # Architecture, data flow, modules, dataset, and execution logs
├── images/                      # Project screenshots directory
├── telematics/                  # Core Python package (simulation, validation, server, visualizer)
├── tests/                       # Unit and integration test suite (53 tests)
├── .env.example                 # Safe environment variable template
├── .gitignore                   # Ignored caches, OS files, local .env, and scratch folders
└── README.md                    # Project overview and usage guide
```

---

## Current Limitations & Pending Work

- **Simulated Device Control Only:** Lock/unlock transitions are managed strictly in software memory; no physical relay, CAN-bus, or OBD-II hardware is connected.
- **No External Alert Delivery:** `SimulatedNotifier` records notifications locally (`SIMULATED_DELIVERED`); external SMS, email, webhook, or push delivery is not connected.
- **Pending Hardware & Cloud Verification:** Physical ESP32/GPS bench testing and live InfluxDB v2.x / Grafana cloud verification remain pending until target hardware and cloud credentials are provisioned.
- **Synthetic Acceptance Scope:** Local acceptance checks validate software logic on recorded/synthetic routes and do not establish physical GPS receiver accuracy.
