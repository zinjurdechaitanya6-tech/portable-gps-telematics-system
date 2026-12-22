# Modules & Components

> **Status:** Milestone 1 Implemented.

## Module Inventory

### 1. `telematics/models.py`
- **`EngineState(str, Enum)`:** `UNLOCKED`, `LOCKED`.
- **`GPSRecord` (frozen dataclass):** Holds validated `vehicle_id`, UTC `timestamp`, `latitude`, `longitude`, `speed_kmh`.
- **`TelemetrySnapshot` (frozen dataclass):** Pairs a `GPSRecord` with the active `EngineState`.

### 2. `telematics/simulator.py`
- **`GPSSimulator`:** Local single-vehicle GPS generator.
  - Supports configurable initial coordinates, base speed, heading, start time, and `seed` for deterministic runs.
  - `step(dt_seconds=1.0, engine_state=EngineState.UNLOCKED) -> dict`: Advances position and speed when `UNLOCKED`, or freezes position with `0.0` speed when `LOCKED`.

### 3. `telematics/validator.py`
- **`ValidationError(ValueError)`:** Raised on malformed or out-of-bounds payloads.
- **`parse_and_validate_gps(raw: dict | str) -> GPSRecord`:**
  - Parses JSON strings or dicts, enforces required fields (`vehicle_id`, `timestamp`, `latitude`, `longitude`, `speed_kmh`/`speed`).
  - Rejects booleans, `NaN`/`Inf`, naive datetimes, malformed ISO-8601 strings, out-of-range coordinates, and negative speeds.

### 4. `telematics/engine_control.py`
- **`InvalidStateTransitionError(ValueError)`:** Raised on invalid state types or redundant transitions (`LOCKED -> LOCKED`, `UNLOCKED -> UNLOCKED`).
- **`StateTransitionEvent` (frozen dataclass):** Records UTC timestamp, `from_state`, `to_state`, and `reason`.
- **`SimulatedEngineController`:** In-memory state machine with `lock()`, `unlock()`, `transition_to()`, and `history`. No physical vehicle controls are connected.

### 5. `telematics/display.py`
- **`LocalTelemetryDisplay`:** Maintains a bounded `deque` (`max_history=50`) of `TelemetrySnapshot` items, tracks `total_updates`, and stores active per-vehicle alerts via `set_alerts(alerts_by_vehicle)`.
  - `render(history_limit=10) -> str`: Renders latest vehicle ID, UTC timestamp, coordinates, speed, simulated engine state, the latest `history_limit` (default `10`) telemetry updates, and an `ACTIVE ALERTS` section. Raises `ValueError` if `history_limit <= 0`.
  - `show(history_limit=10, clear_screen=False, stream=None) -> None`: Writes the dashboard to `stream` (defaults to `sys.stdout`), optionally clearing the terminal with ANSI escape codes.

### 6. `telematics/monitoring.py`
- **`AlertType(str, Enum)`:** `OVERSPEED`, `STALE_TELEMETRY`, `MOVEMENT_WHILE_LOCKED`, `GEOFENCE_EXIT`.
- **`haversine_distance_m(lat1, lon1, lat2, lon2) -> float`:** Great-circle distance in metres (Earth radius `6,371,000 m`).
- **`GeofenceConfig`:** Configurable circular geofence (`center_lat`, `center_lon`, `radius_m=200.0`).
- **`AlertConfig` & `AlertEvent`:** Configurable thresholds (`overspeed_kmh`, `stale_after_seconds`, `locked_speed_tolerance_kmh`, `coordinate_tolerance_deg`, `default_geofence`, `geofences_by_vehicle`) and structured per-vehicle alert events.
- **`ingest_telemetry_json(raw, default_engine_state=EngineState.UNLOCKED) -> TelemetrySnapshot`:** Parses JSON/dict payloads using `parse_and_validate_gps` and validates optional `ignition_state` / `engine_state`.
- **`VehicleMonitor`:** Tracks latest reading (`latest_for`, `all_latest`), per-vehicle geofences (`set_geofence`, `geofence_for`), and active alerts (`alerts_for`, `all_alerts`) independently per vehicle. Supports an injectable `clock` callable for deterministic time checks and automatically refreshes `STALE_TELEMETRY` alerts whenever `ingest()`, `alerts_for()`, `all_alerts()`, or `check_stale()` is called (clearing stale alerts when fresh readings arrive).

### 7. `telematics/nmea.py`
- **`NMEAError`, `NMEAChecksumError`, `NMEAMissingFixError`, `NMEAParseError`:** Subclasses of `ValidationError` for NMEA framing/checksum, void fixes, and malformed fields.
- **`verify_nmea_checksum` & `compute_nmea_checksum`:** Validates `$...*HH` XOR checksums.
- **`parse_rmc_to_telemetry(sentence, vehicle_id, ignition_state) -> dict`:** Converts valid `$GPRMC`/`$GNRMC` sentences into the project's telemetry dict format:
  - Supported RMC fields: `0` (sentence ID ending in `RMC`), `1` (UTC time `hhmmss[.sss]`), `2` (status `A` valid / `V` missing fix), `3`–`4` (latitude `ddmm.mmmm` + `N`/`S`), `5`–`6` (longitude `dddmm.mmmm` + `E`/`W`), `7` (speed over ground in knots, required — empty/missing speed raises `NMEAParseError` instead of defaulting to `0.0`), and `9` (UTC date `ddmmyy`).
  - Two-digit year interpretation (`yy` in `ddmmyy`): `00`–`79` maps to `2000`–`2079`, and `80`–`99` maps to `1980`–`1999`.
- **`load_nmea_file(file_path, vehicle_id, ignition_state, skip_invalid=False) -> list[dict]`:** Loads recorded NMEA files for local monitoring ingestion.

### 8. `telematics/storage.py`
- **`TelemetryWriteError(OSError)`:** Raised with context when creating directories, validating existing CSV headers, or writing to the CSV file fails.
- **`TelemetryReadError(ValueError)`:** Raised when a recorded CSV is missing, empty, has invalid headers, has malformed rows, or contains invalid GPS/`engine_state` values.
- **`CSVTelemetryWriter`:** Appends validated `TelemetrySnapshot` records to a local CSV file with columns `vehicle_id`, `timestamp_utc`, `latitude`, `longitude`, `speed_kmh`, `engine_state`. Validates existing header compatibility before appending and writes headers only when new or empty.
- **`read_telemetry_csv(file_path) -> list[TelemetrySnapshot]`:** Reads and validates all rows from a recorded CSV file.

### 7. `telematics/visualizer.py`
- **`group_snapshots_by_vehicle(snapshots) -> dict[str, list[TelemetrySnapshot]]`:** Groups validated telemetry snapshots by `vehicle_id` (sorted vehicle order, chronological per-vehicle order).
- **`generate_route_html(snapshots, monitor=None, alert_config=None) -> str`:** Builds a standalone HTML dashboard reusing `VehicleMonitor` for per-vehicle alert evaluation (`#alert-banner`), a live speed gauge (`#speed-gauge`), a per-vehicle latest telemetry & simulated lock status table (`#fleet-latest-table`), a `#vehicle-select` fleet dropdown, an interactive **OpenStreetMap + Leaflet** geographic map (`#geo-map`) with `START`/`DESTINATION` markers and animated tracker marker, an automatic **offline SVG fallback** (`#svg-fallback`) when map tiles are unavailable, interactive playback (`Play`, `Pause`, `Reset`, `0.5×`/`1×`/`2×`, timeline slider), live selected-point readout including cumulative traveled distance (`#pb-distance`), summary cards, responsive narrow-screen CSS, and a per-vehicle route history table. Raw GPS coordinates are displayed without map-snapping. Switching vehicles stops playback and resets to step `1`.
- **`_is_same_target(in_path, out_path) -> bool`:** Guards against overwriting the input CSV using `Path.resolve()` and `Path.samefile()` (for existing paths, hard links, and symlinks).
- **`visualize_csv_to_html(csv_path, html_path=None) -> Path`:** Validates non-overwrite, reads a recorded CSV via `read_telemetry_csv`, generates the standalone HTML report, and writes it to `html_path` (defaulting to `<csv_stem>.html`).

### 8. `telematics/adapters.py`
- **`TelemetryStorageAdapter` (ABC):** Defines `write_snapshot(snapshot)` and `query_history(vehicle_id, start_utc, end_utc)`.
- **`InMemoryTelemetryAdapter` & `CSVTelemetryAdapter`:** Local simulated and CSV-backed implementations preserving `CSVTelemetryWriter` / `read_telemetry_csv`.
- **`InfluxDBTelemetryAdapter` (`SUPPORTED_VERSION = "InfluxDB 2.x (v2.0 - v2.7)"`):** Formats Line Protocol writes (`/api/v2/write`) and Flux queries (`/api/v2/query`) using Python standard library `urllib.request` (with injectable `request_fn` for offline testing).

### 9. `telematics/analytics.py`
- **`RouteAnalytics` & `compute_route_analytics(snapshots, idle_speed_threshold_kmh=1.0, max_interval_seconds=300.0)`:** Computes total Haversine distance (`haversine_distance_m`), time-weighted average speed, and idle time.
  - **Single-point routes:** Returns `0.0` duration, `0.0` distance, `0.0` idle time, and `None` (unavailable) for `time_weighted_avg_speed_kmh`.
  - **Duplicate timestamps (`dt == 0.0`):** Zero-second intervals are skipped so they add no distance, idle time, or weight; if no positive-duration intervals remain, `time_weighted_avg_speed_kmh` is `None` (unavailable).
  - **Long gaps (`dt > max_interval_seconds`):** Excluded from distance, duration, idle time, and weighted speed (counted in `excluded_gap_count`).
- **`query_and_analyze_route(adapter, vehicle_id, start_utc, end_utc, ...)`:** Queries any `TelemetryStorageAdapter` and returns `(history, RouteAnalytics)`.

### 11. `telematics/notifications.py`
- **`format_alert_notification(alert) -> tuple[str, str]`:** Formats `AlertEvent` instances into `(subject, body)` for each `AlertType`.
- **`NotificationRecord`:** Frozen dataclass storing local simulated delivery results (`vehicle_id`, `alert_type`, `channel`, `status="SIMULATED_DELIVERED"`, `subject`, `message`, `timestamp`).
- **`SimulatedNotifier`:** Edge-triggered local notification dispatcher that deduplicates ongoing `(vehicle_id, alert_type)` alerts and emits a new `NotificationRecord` if an alert clears and later recurs.

### 12. `telematics/acceptance.py`
- **`AcceptanceThresholds`, `SampleErrorMetrics`, `AcceptanceCheckResult`, `AcceptanceReport`:** Structured thresholds and pass/fail results for local acceptance testing.
- **`evaluate_synchronized_samples(observed, reference, thresholds)`:** Computes Haversine position error (m), absolute speed error (km/h), and percentage speed error (explicitly `None` when `reference_speed_kmh == 0.0`).
- **`run_local_acceptance_suite(thresholds=None, report_path=None)`:** Verifies synchronized GPS accuracy, geofence exit/return, simulated locked-state movement, stale telemetry, and notification deduplication/recurrence, generating a Markdown pass/fail report.

### 13. `telematics/main.py`
- **`run_demo(...)`, `run_fleet_demo(...)`, `run_stale_demo(...)`, `run_nmea_demo(...)`, & `main()`:** CLI orchestrator supporting live simulation, offline route visualization (`--visualize-csv`), route analytics (`--analyze-csv`, `--start-utc`, `--end-utc`), and NMEA ingestion (`--nmea-file`). Handles `StorageAdapterError`, `TelemetryReadError`, `TelemetryWriteError`, and `ValueError` cleanly on stderr with exit code `1`.
