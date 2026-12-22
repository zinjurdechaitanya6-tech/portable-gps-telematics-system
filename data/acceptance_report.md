# Local Acceptance Test Report (Simulated Scope)

- **Generated (UTC):** 2026-12-20 16:13:12 UTC
- **Overall Status:** **PASS**
- **Scope:** Local synthetic/recorded routes only; synthetic accuracy checks do not establish physical GPS accuracy. Hardware deployment remains pending and physical relay actuation is excluded.

## Acceptance Checks

| Check | Threshold | Observed | Result |
| :--- | :--- | :--- | :--- |
| Synchronized GPS Position & Speed Accuracy | pos <= 5.0 m, abs_spd <= 1.5 km/h, pct_spd <= 5.0% (when ref > 0) | max_pos=2.00 m, max_abs_spd=1.20 km/h, max_pct=2.00% | **PASS** |
| Geofence Exit & Return-to-Zone | GEOFENCE_EXIT at > 200 m; cleared at <= 200 m | exit_alerts=['GEOFENCE_EXIT'], return_alerts=0 | **PASS** |
| Simulated Locked-State Movement | MOVEMENT_WHILE_LOCKED triggered when LOCKED & moving | alerts=['MOVEMENT_WHILE_LOCKED'] | **PASS** |
| Stale Telemetry Detection | STALE_TELEMETRY triggered after > 10.0s silence | alerts_at_12s=['MOVEMENT_WHILE_LOCKED', 'STALE_TELEMETRY'] | **PASS** |
| Notification Deduplication & Recurrence | 1st=1 sent, ongoing=0 sent, recurrence=1 sent | 1st=1, ongoing=0, recurrence=1 | **PASS** |

## Synchronized Sample Error Metrics

> Note: Percentage speed error is marked `N/A (ref=0.0)` for zero-speed reference samples.

| Timestamp (UTC) | Position Error (m) | Abs Speed Error (km/h) | Speed Error (%) | Result |
| :--- | :--- | :--- | :--- | :--- |
| 2026-12-20 21:00:00 UTC | 1.200 | 0.000 | N/A (ref=0.0) | PASS |
| 2026-12-20 21:00:05 UTC | 2.000 | 0.800 | 2.00% | PASS |
| 2026-12-20 21:00:10 UTC | 1.800 | 1.200 | 2.00% | PASS |
