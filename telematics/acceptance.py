"""Local simulated acceptance test suite and pass/fail report generator."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
from typing import Optional, Union

from telematics.models import EngineState, TelemetrySnapshot
from telematics.monitoring import (
    AlertConfig,
    AlertType,
    GeofenceConfig,
    VehicleMonitor,
    haversine_distance_m,
)
from telematics.notifications import SimulatedNotifier
from telematics.validator import parse_and_validate_gps


@dataclass(frozen=True)
class AcceptanceThresholds:
    """Pass/fail thresholds for synchronized GPS position and speed checks."""

    max_position_error_m: float = 5.0
    max_abs_speed_error_kmh: float = 1.5
    max_speed_error_pct: float = 5.0

    def __post_init__(self) -> None:
        for field_name, val in (
            ("max_position_error_m", self.max_position_error_m),
            ("max_abs_speed_error_kmh", self.max_abs_speed_error_kmh),
            ("max_speed_error_pct", self.max_speed_error_pct),
        ):
            if isinstance(val, bool) or not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{field_name} must be a finite non-negative number, got {val!r}.")


@dataclass(frozen=True)
class SampleErrorMetrics:
    """Position and speed error for one synchronized (observed, reference) pair."""

    timestamp: datetime
    position_error_m: float
    abs_speed_error_kmh: float
    speed_error_pct: Optional[float]  # None when reference speed is 0.0 km/h
    passed: bool


@dataclass(frozen=True)
class AcceptanceCheckResult:
    """Result of an individual acceptance check."""

    name: str
    threshold: str
    observed: str
    passed: bool


@dataclass(frozen=True)
class AcceptanceReport:
    """Aggregated local acceptance suite results."""

    generated_at_utc: datetime
    overall_passed: bool
    sample_metrics: list[SampleErrorMetrics]
    checks: list[AcceptanceCheckResult]


def evaluate_synchronized_samples(
    observed: list[TelemetrySnapshot],
    reference: list[TelemetrySnapshot],
    thresholds: Optional[AcceptanceThresholds] = None,
) -> list[SampleErrorMetrics]:
    """Compute position error (m) and speed error against synchronized reference samples."""
    limits = thresholds or AcceptanceThresholds()
    if len(observed) != len(reference) or not observed:
        raise ValueError("observed and reference must be non-empty lists of equal length.")

    metrics: list[SampleErrorMetrics] = []
    for obs, ref in zip(observed, reference):
        if obs.record.vehicle_id != ref.record.vehicle_id:
            raise ValueError(
                f"Mismatched vehicle_id: observed={obs.record.vehicle_id!r}, reference={ref.record.vehicle_id!r}."
            )
        if obs.record.timestamp != ref.record.timestamp:
            raise ValueError(
                f"Unsynchronized timestamps: observed={obs.record.timestamp}, reference={ref.record.timestamp}."
            )
        pos_err_m = haversine_distance_m(
            ref.record.latitude,
            ref.record.longitude,
            obs.record.latitude,
            obs.record.longitude,
        )
        abs_spd_err = abs(obs.record.speed_kmh - ref.record.speed_kmh)
        if ref.record.speed_kmh == 0.0:
            spd_err_pct: Optional[float] = None
        else:
            spd_err_pct = (abs_spd_err / ref.record.speed_kmh) * 100.0

        passed = (
            pos_err_m <= limits.max_position_error_m
            and abs_spd_err <= limits.max_abs_speed_error_kmh
            and (spd_err_pct is None or spd_err_pct <= limits.max_speed_error_pct)
        )
        metrics.append(
            SampleErrorMetrics(
                timestamp=ref.record.timestamp,
                position_error_m=round(pos_err_m, 3),
                abs_speed_error_kmh=round(abs_spd_err, 3),
                speed_error_pct=round(spd_err_pct, 3) if spd_err_pct is not None else None,
                passed=passed,
            )
        )
    return metrics


def _make_snap(
    vehicle_id: str,
    ts: datetime,
    lat: float,
    lon: float,
    speed_kmh: float,
    state: EngineState = EngineState.UNLOCKED,
) -> TelemetrySnapshot:
    rec = parse_and_validate_gps(
        {
            "vehicle_id": vehicle_id,
            "timestamp": ts.isoformat(),
            "latitude": lat,
            "longitude": lon,
            "speed_kmh": speed_kmh,
        }
    )
    return TelemetrySnapshot(record=rec, engine_state=state)


def render_acceptance_report_markdown(report: AcceptanceReport) -> str:
    """Format an AcceptanceReport as a human-readable Markdown pass/fail report."""
    status = "PASS" if report.overall_passed else "FAIL"
    lines = [
        "# Local Acceptance Test Report (Simulated Scope)",
        "",
        f"- **Generated (UTC):** {report.generated_at_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Overall Status:** **{status}**",
        "- **Scope:** Local synthetic/recorded routes only; synthetic accuracy checks do not establish physical GPS accuracy. Hardware deployment remains pending and physical relay actuation is excluded.",
        "",
        "## Acceptance Checks",
        "",
        "| Check | Threshold | Observed | Result |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for chk in report.checks:
        res = "PASS" if chk.passed else "FAIL"
        lines.append(f"| {chk.name} | {chk.threshold} | {chk.observed} | **{res}** |")

    lines.extend(
        [
            "",
            "## Synchronized Sample Error Metrics",
            "",
            "> Note: Percentage speed error is marked `N/A (ref=0.0)` for zero-speed reference samples.",
            "",
            "| Timestamp (UTC) | Position Error (m) | Abs Speed Error (km/h) | Speed Error (%) | Result |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for m in report.sample_metrics:
        pct_str = f"{m.speed_error_pct:.2f}%" if m.speed_error_pct is not None else "N/A (ref=0.0)"
        res = "PASS" if m.passed else "FAIL"
        lines.append(
            f"| {m.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')} | "
            f"{m.position_error_m:.3f} | {m.abs_speed_error_kmh:.3f} | {pct_str} | {res} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_local_acceptance_suite(
    thresholds: Optional[AcceptanceThresholds] = None,
    report_path: Optional[Union[str, Path]] = None,
) -> AcceptanceReport:
    """Execute the local acceptance checks and optionally write a Markdown report."""
    limits = thresholds or AcceptanceThresholds()
    t0 = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
    m_per_deg = haversine_distance_m(12.9716, 77.5946, 13.9716, 77.5946)

    # 1. Synchronized route samples (including zero-speed sample)
    ref_samples = [
        _make_snap("VEH-ACC", t0, 12.971600, 77.594600, 0.0, EngineState.LOCKED),
        _make_snap("VEH-ACC", t0 + timedelta(seconds=5), 12.972000, 77.595000, 40.0, EngineState.UNLOCKED),
        _make_snap("VEH-ACC", t0 + timedelta(seconds=10), 12.972500, 77.595500, 60.0, EngineState.UNLOCKED),
    ]
    obs_samples = [
        _make_snap("VEH-ACC", t0, 12.971600 + (1.2 / m_per_deg), 77.594600, 0.0, EngineState.LOCKED),
        _make_snap("VEH-ACC", t0 + timedelta(seconds=5), 12.972000 + (2.0 / m_per_deg), 77.595000, 40.8, EngineState.UNLOCKED),
        _make_snap("VEH-ACC", t0 + timedelta(seconds=10), 12.972500 + (1.8 / m_per_deg), 77.595500, 58.8, EngineState.UNLOCKED),
    ]
    sample_metrics = evaluate_synchronized_samples(obs_samples, ref_samples, thresholds=limits)
    max_pos = max(m.position_error_m for m in sample_metrics)
    max_abs_spd = max(m.abs_speed_error_kmh for m in sample_metrics)
    pct_vals = [m.speed_error_pct for m in sample_metrics if m.speed_error_pct is not None]
    max_pct = max(pct_vals) if pct_vals else 0.0

    checks: list[AcceptanceCheckResult] = [
        AcceptanceCheckResult(
            name="Synchronized GPS Position & Speed Accuracy",
            threshold=(
                f"pos <= {limits.max_position_error_m:.1f} m, "
                f"abs_spd <= {limits.max_abs_speed_error_kmh:.1f} km/h, "
                f"pct_spd <= {limits.max_speed_error_pct:.1f}% (when ref > 0)"
            ),
            observed=f"max_pos={max_pos:.2f} m, max_abs_spd={max_abs_spd:.2f} km/h, max_pct={max_pct:.2f}%",
            passed=all(m.passed for m in sample_metrics),
        )
    ]

    # 2. Geofence exit & return-to-zone
    clock_state = {"now": t0}
    monitor = VehicleMonitor(
        config=AlertConfig(
            overspeed_kmh=80.0,
            stale_after_seconds=10.0,
            default_geofence=GeofenceConfig(center_lat=12.9716, center_lon=77.5946, radius_m=200.0),
        ),
        clock=lambda: clock_state["now"],
    )
    notifier = SimulatedNotifier()

    _, geo_out = monitor.ingest(
        {
            "vehicle_id": "VEH-ACC",
            "timestamp": t0.isoformat(),
            "latitude": 12.9716 + (300.0 / m_per_deg),
            "longitude": 77.5946,
            "speed_kmh": 30.0,
            "ignition_state": "UNLOCKED",
        }
    )
    notifier.process_alerts(monitor.all_alerts())
    clock_state["now"] = t0 + timedelta(seconds=2)
    _, geo_back = monitor.ingest(
        {
            "vehicle_id": "VEH-ACC",
            "timestamp": clock_state["now"].isoformat(),
            "latitude": 12.9716 + (50.0 / m_per_deg),
            "longitude": 77.5946,
            "speed_kmh": 20.0,
            "ignition_state": "UNLOCKED",
        }
    )
    notifier.process_alerts(monitor.all_alerts())
    geo_ok = ([a.alert_type for a in geo_out] == [AlertType.GEOFENCE_EXIT]) and (geo_back == [])
    checks.append(
        AcceptanceCheckResult(
            name="Geofence Exit & Return-to-Zone",
            threshold="GEOFENCE_EXIT at > 200 m; cleared at <= 200 m",
            observed=f"exit_alerts={[a.alert_type.value for a in geo_out]}, return_alerts={len(geo_back)}",
            passed=geo_ok,
        )
    )

    # 3. Simulated locked-state movement
    clock_state["now"] = t0 + timedelta(seconds=4)
    _, lock_alerts = monitor.ingest(
        {
            "vehicle_id": "VEH-ACC",
            "timestamp": clock_state["now"].isoformat(),
            "latitude": 12.9716 + (60.0 / m_per_deg),
            "longitude": 77.5946,
            "speed_kmh": 15.0,
            "ignition_state": "LOCKED",
        }
    )
    notifier.process_alerts(monitor.all_alerts())
    lock_ok = AlertType.MOVEMENT_WHILE_LOCKED in [a.alert_type for a in lock_alerts]
    checks.append(
        AcceptanceCheckResult(
            name="Simulated Locked-State Movement",
            threshold="MOVEMENT_WHILE_LOCKED triggered when LOCKED & moving",
            observed=f"alerts={[a.alert_type.value for a in lock_alerts]}",
            passed=lock_ok,
        )
    )

    # 4. Stale telemetry timeout & notification deduplication / recurrence
    clock_state["now"] = t0 + timedelta(seconds=16)  # 12s since +4s > 10s
    stale_1 = monitor.alerts_for("VEH-ACC")
    sent_stale_1 = notifier.process_alerts(monitor.all_alerts())
    clock_state["now"] = t0 + timedelta(seconds=18)
    stale_2 = monitor.alerts_for("VEH-ACC")
    sent_stale_2 = notifier.process_alerts(monitor.all_alerts())  # deduplicated -> 0 new

    # Clear stale with fresh reading, then trigger stale again -> recurrence emits 1 new
    clock_state["now"] = t0 + timedelta(seconds=19)
    monitor.ingest(
        {
            "vehicle_id": "VEH-ACC",
            "timestamp": clock_state["now"].isoformat(),
            "latitude": 12.9716 + (60.0 / m_per_deg),
            "longitude": 77.5946,
            "speed_kmh": 0.0,
            "ignition_state": "LOCKED",
        }
    )
    notifier.process_alerts(monitor.all_alerts())
    clock_state["now"] = t0 + timedelta(seconds=31)  # 12s since +19s > 10s
    monitor.alerts_for("VEH-ACC")
    sent_stale_recur = notifier.process_alerts(monitor.all_alerts())

    stale_ok = (
        AlertType.STALE_TELEMETRY in [a.alert_type for a in stale_1]
        and AlertType.STALE_TELEMETRY in [a.alert_type for a in stale_2]
    )
    dedup_ok = (len(sent_stale_1) == 1) and (len(sent_stale_2) == 0) and (len(sent_stale_recur) == 1)

    checks.append(
        AcceptanceCheckResult(
            name="Stale Telemetry Detection",
            threshold="STALE_TELEMETRY triggered after > 10.0s silence",
            observed=f"alerts_at_12s={[a.alert_type.value for a in stale_1]}",
            passed=stale_ok,
        )
    )
    checks.append(
        AcceptanceCheckResult(
            name="Notification Deduplication & Recurrence",
            threshold="1st=1 sent, ongoing=0 sent, recurrence=1 sent",
            observed=f"1st={len(sent_stale_1)}, ongoing={len(sent_stale_2)}, recurrence={len(sent_stale_recur)}",
            passed=dedup_ok,
        )
    )

    report = AcceptanceReport(
        generated_at_utc=datetime.now(timezone.utc),
        overall_passed=all(c.passed for c in checks),
        sample_metrics=sample_metrics,
        checks=checks,
    )

    if report_path is not None:
        out = Path(report_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_acceptance_report_markdown(report), encoding="utf-8")

    return report
