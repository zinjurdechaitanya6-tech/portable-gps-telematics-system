# Data Flow

> **Status:** Milestone 10 Implemented (Offline NMEA parsing -> JSON ingestion -> per-vehicle monitoring & alerts -> CSV/HTML).

## End-to-End Pipeline
1. **Engine State Check (`SimulatedEngineController`):** Determines the current simulated `EngineState` (`UNLOCKED` or `LOCKED`).
2. **Telemetry Generation (`GPSSimulator.step` or `load_nmea_file`):**
   - *Simulator path:* Advances simulation clock, updates speed/position when `UNLOCKED`, holds stationary `0.0` when `LOCKED`.
   - *Offline NMEA path (`telematics/nmea.py`):* Reads recorded `$GPRMC`/`$GNRMC` sentences, verifies XOR `*CS` checksums, rejects missing fixes (`status='V'`), converts `ddmm.mmmm` / `dddmm.mmmm` to decimal degrees, converts knots to km/h (`* 1.852`), and emits standard telemetry dicts.
3. **Local JSON Ingestion & Validation (`ingest_telemetry_json` -> `parse_and_validate_gps`):**
   - Accepts a `dict` or JSON string (supporting optional `ignition_state` / `engine_state`).
   - Validates non-empty `vehicle_id`, timezone-aware ISO-8601 `timestamp` (normalized to UTC), finite `latitude` in `[-90.0, 90.0]`, finite `longitude` in `[-180.0, 180.0]`, finite `speed_kmh >= 0.0`, and valid `EngineState`.
   - Raises `ValidationError` on any violation; otherwise returns a `TelemetrySnapshot`.
4. **Per-Vehicle Monitoring & Alerts (`VehicleMonitor`):**
   - Evaluates configurable `AlertConfig` rules (`OVERSPEED`, `STALE_TELEMETRY`, `MOVEMENT_WHILE_LOCKED`, and Haversine-based `GEOFENCE_EXIT` with default `200 m` radius) against each vehicle's previous reading, per-vehicle geofence, and reference time.
   - Updates `latest_for(vehicle_id)` and `alerts_for(vehicle_id)` independently per vehicle.
5. **Persistence (`CSVTelemetryWriter`, optional via `--output-file`):**
   - Creates parent directories if needed, validates existing header compatibility before appending to non-empty files, writes headers when new/empty, and appends `(vehicle_id, timestamp_utc, latitude, longitude, speed_kmh, engine_state)`.
   - Raises `TelemetryWriteError` on `OSError`, invalid path, or incompatible existing CSV headers.
6. **Live Snapshot, Alerts, Notifications & Dashboard Refresh (`LocalTelemetryDisplay` + `SimulatedNotifier`):**
   - Appends the `TelemetrySnapshot` to a bounded `deque` (`max_history=50`), increments `total_updates`, processes active alerts through `SimulatedNotifier` (deduplicating ongoing alerts and recording `SIMULATED_DELIVERED` entries on new/recurrent alerts), updates `set_alerts(...)` and `set_notifications(...)`, and calls `display.show(...)` to render the latest position/status, **latest 10 telemetry updates**, **active alerts**, and **notification history**.
7. **Offline Fleet Route Visualization (`read_telemetry_csv` -> `group_snapshots_by_vehicle` -> `visualize_csv_to_html` via `--visualize-csv`):**
   - Reads and validates CSV headers, row counts, GPS fields, and `engine_state` values (raising `TelemetryReadError` on empty, missing, or malformed files).
   - Groups validated snapshots by `vehicle_id`, independently projects each vehicle's `(longitude, latitude)` into SVG coordinates, and embeds `FLEET_DATA` in a standalone offline HTML report with a `#vehicle-select` dropdown, interactive playback (`Play`, `Pause`, `Reset`, slider, `0.5×`/`1×`/`2×`), and automatic playback reset when switching vehicles.
8. **Route History Query & Analytics (`TelemetryStorageAdapter` -> `compute_route_analytics` via `--analyze-csv`):**
   - Queries historical `TelemetrySnapshot` records by `vehicle_id` and UTC `[start_utc, end_utc]` range via `InMemoryTelemetryAdapter`, `CSVTelemetryAdapter`, or `InfluxDBTelemetryAdapter` (InfluxDB 2.x Line Protocol & Flux).
   - Computes total Haversine distance (`m`/`km`), time-weighted average speed (`km/h`), and idle time (`s`).

## Input / Output Contracts
- **Simulator Output / Validator Input:**
  ```json
  {
    "vehicle_id": "VEH-001",
    "timestamp": "2026-12-20T14:28:38+00:00",
    "latitude": 12.97167,
    "longitude": 77.594661,
    "speed_kmh": 36.7
  }
  ```
- **Validator Output:** `GPSRecord(vehicle_id: str, timestamp: datetime [UTC], latitude: float, longitude: float, speed_kmh: float)`
- **Display Output:** Formatted ASCII report showing `LATEST POSITION & STATUS` and `UPDATE HISTORY`.
