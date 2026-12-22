# Dataset

> **Status:** Milestone 1 uses synthetic/simulated telemetry only.

## Source & Description
- **Source:** Locally generated in real time by `GPSSimulator` (`telematics/simulator.py`), or parsed offline from recorded GPS NMEA-0183 `$*RMC` logs (`telematics/nmea.py`, e.g., `data/sample_nmea.nmea`). When `--output-file` is provided, validated records are persisted to a local CSV file (e.g., `data/demo_telemetry.csv`) alongside the simulated `engine_state`.
- **NMEA RMC Conversion Notes:** Latitude (`ddmm.mmmm` + `N`/`S`) and longitude (`dddmm.mmmm` + `E`/`W`) convert to decimal degrees; speed in knots (`field 7`, required) converts to km/h (`* 1.852`); two-digit years (`yy` in `field 9`) map `00–79` to `2000–2079` and `80–99` to `1980–1999`.

## Schema & Features
| Field | Type | Constraints / Units |
| :--- | :--- | :--- |
| `vehicle_id` | `str` | Non-empty identifier (e.g., `"VEH-001"`) |
| `timestamp` | `datetime` (ISO-8601 input) | Timezone-aware, normalized to UTC |
| `latitude` | `float` | Finite, `[-90.0, 90.0]` degrees |
| `longitude` | `float` | Finite, `[-180.0, 180.0]` degrees |
| `speed_kmh` | `float` | Finite, `>= 0.0` km/h |

## Preprocessing & Splits
- Not applicable in Milestone 1 (no ML model training yet; records are validated individually at ingestion).
