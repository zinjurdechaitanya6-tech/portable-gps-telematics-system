"""CLI entry point for the local vehicle telematics demonstration."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Optional, TextIO

from telematics.acceptance import run_local_acceptance_suite
from telematics.adapters import CSVTelemetryAdapter, StorageAdapterError
from telematics.analytics import RouteAnalytics, query_and_analyze_route
from telematics.display import LocalTelemetryDisplay
from telematics.engine_control import InvalidStateTransitionError, SimulatedEngineController
from telematics.models import EngineState, TelemetrySnapshot
from telematics.monitoring import AlertConfig, GeofenceConfig, VehicleMonitor
from telematics.nmea import load_nmea_file
from telematics.notifications import SimulatedNotifier
from telematics.simulator import GPSSimulator
from telematics.storage import (
    CSVTelemetryWriter,
    TelemetryReadError,
    TelemetryWriteError,
    read_telemetry_csv,
)
from telematics.validator import parse_and_validate_gps
from telematics.visualizer import _is_same_target, visualize_csv_to_html


def run_demo(
    vehicle_id: str = "VEH-001",
    steps: int = 6,
    interval: float = 0.2,
    seed: Optional[int] = 42,
    lock_at: Optional[int] = 3,
    unlock_at: Optional[int] = 5,
    history_limit: int = 10,
    clear_screen: bool = False,
    output_stream: Optional[TextIO] = None,
    output_file: Optional[str] = None,
    alert_config: Optional[AlertConfig] = None,
) -> LocalTelemetryDisplay:
    """Run a local simulated telematics loop, updating alerts, dashboard, and optional CSV."""
    simulator = GPSSimulator(vehicle_id=vehicle_id, seed=seed)
    engine = SimulatedEngineController()
    display = LocalTelemetryDisplay()
    monitor = VehicleMonitor(config=alert_config)
    notifier = SimulatedNotifier()
    writer = CSVTelemetryWriter(output_file) if output_file is not None else None

    for step_num in range(1, steps + 1):
        if lock_at is not None and step_num == lock_at:
            try:
                engine.lock(reason=f"demo step {step_num}")
            except InvalidStateTransitionError:
                pass
        if unlock_at is not None and step_num == unlock_at:
            try:
                engine.unlock(reason=f"demo step {step_num}")
            except InvalidStateTransitionError:
                pass

        raw_payload = simulator.step(dt_seconds=1.0, engine_state=engine.state)
        raw_payload["ignition_state"] = engine.state.value
        snapshot, _ = monitor.ingest(
            raw_payload,
            now=parse_and_validate_gps(raw_payload).timestamp,
            default_engine_state=engine.state,
        )
        if writer is not None:
            writer.append(snapshot)
        display.record(snapshot)
        alerts_now = monitor.all_alerts(now=snapshot.record.timestamp)
        notifier.process_alerts(alerts_now)
        display.set_alerts(alerts_now)
        display.set_notifications(notifier.history)
        display.show(
            history_limit=history_limit,
            clear_screen=clear_screen,
            stream=output_stream,
        )

        if interval > 0 and step_num < steps:
            time.sleep(interval)

    return display


def run_stale_demo(
    vehicle_id: str = "VEH-001",
    stale_after_seconds: float = 5.0,
    active_steps: int = 2,
    pause_ticks: int = 7,
    resume_steps: int = 2,
    interval: float = 0.0,
    seed: Optional[int] = 42,
    clear_screen: bool = False,
    output_stream: Optional[TextIO] = None,
    start_time: Optional[datetime] = None,
) -> tuple[LocalTelemetryDisplay, VehicleMonitor]:
    """Demonstrate telemetry pause, periodic dashboard refresh, STALE_TELEMETRY, and clearing."""
    base_time = (
        start_time.astimezone(timezone.utc)
        if start_time is not None
        else datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
    )
    sim_clock = {"now": base_time}
    simulator = GPSSimulator(vehicle_id=vehicle_id, seed=seed, start_time=base_time)
    engine = SimulatedEngineController()
    display = LocalTelemetryDisplay()
    monitor = VehicleMonitor(
        config=AlertConfig(stale_after_seconds=stale_after_seconds),
        clock=lambda: sim_clock["now"],
    )
    notifier = SimulatedNotifier()

    def _sleep_if_needed() -> None:
        if interval > 0:
            time.sleep(interval)

    # 1. Active telemetry phase
    for _ in range(active_steps):
        sim_clock["now"] = sim_clock["now"] + timedelta(seconds=1.0)
        raw_payload = simulator.step(dt_seconds=1.0, engine_state=engine.state)
        raw_payload["ignition_state"] = engine.state.value
        snapshot, _ = monitor.ingest(raw_payload, default_engine_state=engine.state)
        display.record(snapshot)
        alerts_now = monitor.all_alerts()
        notifier.process_alerts(alerts_now)
        display.set_alerts(alerts_now)
        display.set_notifications(notifier.history)
        display.show(clear_screen=clear_screen, stream=output_stream)
        _sleep_if_needed()

    # 2. Paused telemetry phase (periodic dashboard refreshes without new GPS readings)
    for _ in range(pause_ticks):
        sim_clock["now"] = sim_clock["now"] + timedelta(seconds=1.0)
        alerts_now = monitor.all_alerts()
        notifier.process_alerts(alerts_now)
        display.set_alerts(alerts_now)
        display.set_notifications(notifier.history)
        display.show(clear_screen=clear_screen, stream=output_stream)
        _sleep_if_needed()

    # 3. Resumed telemetry phase (fresh readings aligned with sim_clock clear STALE_TELEMETRY)
    for resume_idx in range(resume_steps):
        sim_clock["now"] = sim_clock["now"] + timedelta(seconds=1.0)
        dt = float(pause_ticks + 1) if resume_idx == 0 else 1.0
        raw_payload = simulator.step(dt_seconds=dt, engine_state=engine.state)
        raw_payload["ignition_state"] = engine.state.value
        snapshot, _ = monitor.ingest(raw_payload, default_engine_state=engine.state)
        display.record(snapshot)
        alerts_now = monitor.all_alerts()
        notifier.process_alerts(alerts_now)
        display.set_alerts(alerts_now)
        display.set_notifications(notifier.history)
        display.show(clear_screen=clear_screen, stream=output_stream)
        _sleep_if_needed()

    return display, monitor


def run_nmea_demo(
    nmea_file: str,
    vehicle_id: str = "VEH-NMEA-01",
    output_file: Optional[str] = None,
    alert_config: Optional[AlertConfig] = None,
    clear_screen: bool = False,
    output_stream: Optional[TextIO] = None,
    skip_invalid: bool = False,
) -> tuple[LocalTelemetryDisplay, VehicleMonitor]:
    """Parse an offline NMEA file and feed records through VehicleMonitor, display, and optional CSV."""
    engine = SimulatedEngineController()
    payloads = load_nmea_file(
        nmea_file,
        vehicle_id=vehicle_id,
        ignition_state=engine.state,
        skip_invalid=skip_invalid,
    )
    display = LocalTelemetryDisplay()
    monitor = VehicleMonitor(config=alert_config)
    notifier = SimulatedNotifier()
    writer = CSVTelemetryWriter(output_file) if output_file is not None else None

    for payload in payloads:
        ts = parse_and_validate_gps(payload).timestamp
        snapshot, _ = monitor.ingest(payload, now=ts, default_engine_state=engine.state)
        if writer is not None:
            writer.append(snapshot)
        display.record(snapshot)
        alerts_now = monitor.all_alerts(now=ts)
        notifier.process_alerts(alerts_now)
        display.set_alerts(alerts_now)
        display.set_notifications(notifier.history)
        display.show(clear_screen=clear_screen, stream=output_stream)

    return display, monitor


_DEMO_FLEET_SPECS = (
    ("VEH-001", 8, 11, 4, 7),
    ("VEH-002", 6, 22, 3, 5),
    ("VEH-003", 5, 33, 2, None),
)
# Documented road-aligned waypoints in Chhatrapati Sambhajinagar (OpenStreetMap arterial roads)
_ROAD_DEMO_ROUTES: dict[str, tuple[tuple[float, float], ...]] = {
    "VEH-001": (
        (19.874200, 75.337200),  # Kranti Chowk (Jalna Rd)
        (19.874600, 75.339700),
        (19.875000, 75.342200),  # Mondha Naka
        (19.875000, 75.342200),  # LOCKED stationary
        (19.875000, 75.342200),  # LOCKED stationary
        (19.875000, 75.342200),  # LOCKED stationary
        (19.875400, 75.344500),
        (19.875800, 75.346800),  # Amarpreet (Jalna Rd)
    ),
    "VEH-002": (
        (19.866500, 75.329800),  # Osmanpura Circle (Adalat Rd)
        (19.868600, 75.331900),
        (19.870800, 75.334000),  # LOCKED stationary
        (19.870800, 75.334000),  # LOCKED stationary
        (19.872500, 75.335600),
        (19.874200, 75.337200),  # Kranti Chowk
    ),
    "VEH-003": (
        (19.876600, 75.351500),  # Seven Hills (Jalna Rd)
        (19.877000, 75.354100),  # LOCKED stationary
        (19.877000, 75.354100),  # LOCKED stationary
        (19.877000, 75.354100),  # LOCKED stationary
        (19.877400, 75.356800),  # Akashwani Chowk
    ),
}
_MANIFEST_FILENAME = ".telematics_demo_manifest.json"


def _sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_demo_manifest(manifest_path: Path) -> dict[str, str]:
    """Load recorded SHA-256 hashes for generated demo outputs (fail-closed on errors)."""
    if not manifest_path.exists():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _is_unmodified_generated_file(path: Path, manifest: dict[str, str]) -> bool:
    """Return True only if path is recorded in the manifest and its SHA-256 hash matches."""
    expected_hash = manifest.get(str(path.resolve()))
    if not expected_hash:
        return False
    try:
        return _sha256_file(path) == expected_hash
    except OSError:
        return False


def _record_demo_manifest(manifest_path: Path, csv_path: Path, html_path: Path) -> None:
    """Persist SHA-256 hashes for generated demo CSV and HTML outputs."""
    manifest = _load_demo_manifest(manifest_path)
    manifest[str(csv_path.resolve())] = _sha256_file(csv_path)
    manifest[str(html_path.resolve())] = _sha256_file(html_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _validate_fleet_demo_targets(
    target_csv: Path,
    target_html: Path,
    manifest_path: Path,
    overwrite: bool,
) -> None:
    """Validate both CSV and HTML targets before modifying any files."""
    if not str(target_csv).strip():
        raise TelemetryWriteError("Output CSV file path must not be empty.")
    if not str(target_html).strip():
        raise TelemetryWriteError("Output HTML file path must not be empty.")
    if target_csv.exists() and target_csv.is_dir():
        raise TelemetryWriteError(f"Expected a CSV file path, found directory: '{target_csv}'.")
    if target_html.exists() and target_html.is_dir():
        raise TelemetryWriteError(f"Expected an HTML file path, found directory: '{target_html}'.")
    if manifest_path.exists() and manifest_path.is_dir():
        raise TelemetryWriteError(f"Expected a manifest file path, found directory: '{manifest_path}'.")
    if _is_same_target(target_csv, target_html):
        raise TelemetryWriteError(
            f"Output HTML path '{target_html}' must not overwrite input CSV '{target_csv}'."
        )
    if _is_same_target(target_csv, manifest_path):
        raise TelemetryWriteError(
            f"Output CSV path '{target_csv}' must not overwrite manifest '{manifest_path}'."
        )
    if _is_same_target(target_html, manifest_path):
        raise TelemetryWriteError(
            f"Output HTML path '{target_html}' must not overwrite manifest '{manifest_path}'."
        )

    if not overwrite:
        manifest = _load_demo_manifest(manifest_path)
        if target_csv.exists() and not _is_unmodified_generated_file(target_csv, manifest):
            raise TelemetryWriteError(
                f"Refusing to overwrite modified or unrecognized file '{target_csv}'. Pass --overwrite to replace it."
            )
        if target_html.exists() and not _is_unmodified_generated_file(target_html, manifest):
            raise TelemetryWriteError(
                f"Refusing to overwrite modified or unrecognized file '{target_html}'. Pass --overwrite to replace it."
            )


def _replace_file(src: Path, dst: Path) -> None:
    """Replace dst with src, falling back to shutil.move across filesystems."""
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _stage_manifest_file(
    manifest_path: Path,
    staged_manifest: Path,
    target_csv: Path,
    staged_csv: Path,
    target_html: Path,
    staged_html: Path,
) -> None:
    """Write updated manifest JSON to staged_manifest using hashes of staged outputs."""
    manifest = _load_demo_manifest(manifest_path)
    manifest[str(target_csv.resolve())] = _sha256_file(staged_csv)
    manifest[str(target_html.resolve())] = _sha256_file(staged_html)
    staged_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_fleet_demo(
    csv_path: str = "data/fleet_telemetry.csv",
    html_path: Optional[str] = None,
    interval: float = 0.0,
    overwrite: bool = False,
) -> tuple[Path, Path]:
    """Generate a fresh, reproducible three-vehicle CSV and offline HTML fleet report."""
    target_csv = Path(csv_path)
    target_html = Path(html_path) if html_path is not None else target_csv.with_suffix(".html")
    manifest_path = target_csv.parent / _MANIFEST_FILENAME

    _validate_fleet_demo_targets(target_csv, target_html, manifest_path, overwrite=overwrite)

    target_csv.parent.mkdir(parents=True, exist_ok=True)
    target_html.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=target_csv.parent) as stage_dir:
        stage_root = Path(stage_dir)
        staged_csv = stage_root / "staged_fleet.csv"
        staged_html = stage_root / "staged_fleet.html"
        staged_manifest = stage_root / "staged_manifest.json"

        writer = CSVTelemetryWriter(staged_csv)
        base_ts = datetime(2026, 12, 20, 15, 10, 0, tzinfo=timezone.utc)
        for vehicle_id, steps, _seed, lock_at, unlock_at in _DEMO_FLEET_SPECS:
            engine = SimulatedEngineController()
            waypoints = _ROAD_DEMO_ROUTES[vehicle_id]
            for step_idx in range(1, steps + 1):
                if lock_at is not None and step_idx == lock_at:
                    engine.lock(reason=f"road demo step {step_idx}")
                if unlock_at is not None and step_idx == unlock_at:
                    engine.unlock(reason=f"road demo step {step_idx}")
                lat, lon = waypoints[step_idx - 1]
                speed_kmh = 0.0 if engine.state == EngineState.LOCKED else 36.0
                rec = parse_and_validate_gps(
                    {
                        "vehicle_id": vehicle_id,
                        "timestamp": (base_ts + timedelta(seconds=step_idx)).isoformat(),
                        "latitude": lat,
                        "longitude": lon,
                        "speed_kmh": speed_kmh,
                    }
                )
                writer.append(TelemetrySnapshot(record=rec, engine_state=engine.state))

        visualize_csv_to_html(staged_csv, staged_html)
        _stage_manifest_file(
            manifest_path=manifest_path,
            staged_manifest=staged_manifest,
            target_csv=target_csv,
            staged_csv=staged_csv,
            target_html=target_html,
            staged_html=staged_html,
        )

        # Back up existing outputs before final replacement so any failure can roll back cleanly
        backups: list[tuple[Path, Optional[Path]]] = []
        for idx, target in enumerate((target_csv, target_html, manifest_path)):
            if target.exists():
                backup_file = stage_root / f"backup_{idx}"
                shutil.copy2(target, backup_file)
                backups.append((target, backup_file))
            else:
                backups.append((target, None))

        try:
            _replace_file(staged_csv, target_csv)
            _replace_file(staged_html, target_html)
            _replace_file(staged_manifest, manifest_path)
        except OSError as exc:
            for target, backup_file in backups:
                try:
                    if backup_file is not None and backup_file.exists():
                        shutil.copy2(backup_file, target)
                    elif target.exists():
                        target.unlink()
                except OSError:
                    pass
            raise TelemetryWriteError(
                f"Failed to finalize fleet demo outputs ('{target_csv}', '{target_html}'): {exc}"
            ) from exc

    return target_csv, target_html


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Run the local vehicle telematics dashboard (simulated only)."
    )
    parser.add_argument("--vehicle-id", default="VEH-001", help="Simulated vehicle ID.")
    parser.add_argument("--steps", type=int, default=6, help="Number of telemetry steps to simulate.")
    parser.add_argument(
        "--interval",
        type=float,
        default=0.2,
        help="Delay in seconds between simulated steps (0 for no delay).",
    )
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducible simulation.")
    parser.add_argument(
        "--lock-at",
        type=int,
        default=3,
        help="Step number to simulate engine lock (0 to disable).",
    )
    parser.add_argument(
        "--unlock-at",
        type=int,
        default=5,
        help="Step number to simulate engine unlock (0 to disable).",
    )
    parser.add_argument(
        "--history-limit",
        type=int,
        default=10,
        help="Number of recent telemetry updates to show in the dashboard history.",
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear the terminal screen before each live dashboard refresh.",
    )
    parser.add_argument(
        "--output-file",
        default=None,
        help="Optional local CSV file path to append validated telemetry records.",
    )
    parser.add_argument(
        "--visualize-csv",
        default=None,
        help="Generate a standalone offline HTML route visualization from a recorded CSV file.",
    )
    parser.add_argument(
        "--html-output",
        default=None,
        help="Optional output HTML file path when using --visualize-csv (defaults to <csv>.html).",
    )
    parser.add_argument(
        "--demo-fleet",
        action="store_true",
        help="Generate a fresh reproducible 3-vehicle CSV and offline HTML fleet report.",
    )
    parser.add_argument(
        "--demo-stale",
        action="store_true",
        help="Run a local demo that pauses telemetry to trigger and clear STALE_TELEMETRY.",
    )
    parser.add_argument(
        "--nmea-file",
        default=None,
        help="Parse an offline GPS NMEA-0183 file and feed records into local monitoring.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow --demo-fleet to overwrite existing unrelated CSV or HTML files.",
    )
    parser.add_argument(
        "--overspeed-kmh",
        type=float,
        default=80.0,
        help="Configurable overspeed alert threshold in km/h (default: 80.0).",
    )
    parser.add_argument(
        "--stale-seconds",
        type=float,
        default=30.0,
        help="Configurable stale telemetry threshold in seconds (default: 30.0).",
    )
    parser.add_argument(
        "--geofence-lat",
        type=float,
        default=None,
        help="Optional geofence centre latitude in degrees.",
    )
    parser.add_argument(
        "--geofence-lon",
        type=float,
        default=None,
        help="Optional geofence centre longitude in degrees.",
    )
    parser.add_argument(
        "--geofence-radius-m",
        type=float,
        default=200.0,
        help="Geofence radius in metres (default: 200.0).",
    )
    parser.add_argument(
        "--analyze-csv",
        default=None,
        help="Compute route history analytics from a recorded CSV file.",
    )
    parser.add_argument(
        "--start-utc",
        default=None,
        help="Optional ISO-8601 UTC start bound for --analyze-csv.",
    )
    parser.add_argument(
        "--end-utc",
        default=None,
        help="Optional ISO-8601 UTC end bound for --analyze-csv.",
    )
    parser.add_argument(
        "--max-interval-seconds",
        type=float,
        default=300.0,
        help="Maximum gap in seconds included in --analyze-csv metrics (default: 300.0).",
    )
    parser.add_argument(
        "--run-acceptance",
        action="store_true",
        help="Run the local simulated acceptance suite and generate a Markdown pass/fail report.",
    )
    parser.add_argument(
        "--report-file",
        default="data/acceptance_report.md",
        help="Output Markdown report path for --run-acceptance (default: data/acceptance_report.md).",
    )
    return parser


def _build_alert_config(args: argparse.Namespace) -> AlertConfig:
    """Build AlertConfig from CLI arguments, validating paired geofence coordinates."""
    if (args.geofence_lat is None) != (args.geofence_lon is None):
        raise ValueError("Both --geofence-lat and --geofence-lon must be provided together.")
    geofence = (
        GeofenceConfig(
            center_lat=args.geofence_lat,
            center_lon=args.geofence_lon,
            radius_m=args.geofence_radius_m,
        )
        if args.geofence_lat is not None and args.geofence_lon is not None
        else None
    )
    return AlertConfig(
        overspeed_kmh=args.overspeed_kmh,
        stale_after_seconds=args.stale_seconds,
        default_geofence=geofence,
    )


def main() -> None:
    """Parse CLI arguments and run the telematics demonstration or CSV visualizer."""
    args = build_parser().parse_args()
    try:
        if args.run_acceptance:
            report = run_local_acceptance_suite(report_path=args.report_file)
            status = "PASS" if report.overall_passed else "FAIL"
            print(f"Acceptance Suite Status: {status} ({len(report.checks)} checks) -> {args.report_file}")
            if not report.overall_passed:
                sys.exit(1)
            return

        if args.analyze_csv is not None:
            adapter = CSVTelemetryAdapter(args.analyze_csv)
            all_snaps = read_telemetry_csv(args.analyze_csv)
            target_vid = args.vehicle_id if args.vehicle_id != "VEH-001" else all_snaps[0].record.vehicle_id
            start_dt = (
                datetime.fromisoformat(args.start_utc.replace("Z", "+00:00"))
                if args.start_utc
                else datetime(1970, 1, 1, tzinfo=timezone.utc)
            )
            end_dt = (
                datetime.fromisoformat(args.end_utc.replace("Z", "+00:00"))
                if args.end_utc
                else datetime(2100, 1, 1, tzinfo=timezone.utc)
            )
            _, metrics = query_and_analyze_route(
                adapter,
                target_vid,
                start_dt,
                end_dt,
                max_interval_seconds=args.max_interval_seconds,
            )
            avg_speed_text = (
                f"{metrics.time_weighted_avg_speed_kmh:.2f} km/h"
                if metrics.time_weighted_avg_speed_kmh is not None
                else "unavailable (no positive-duration intervals)"
            )
            print(
                f"Route Analytics [{metrics.vehicle_id}] | Points: {metrics.point_count} | "
                f"Duration: {metrics.duration_seconds:.1f}s | Distance: {metrics.total_distance_m:.2f} m "
                f"({metrics.total_distance_km:.4f} km) | Time-Weighted Avg Speed: "
                f"{avg_speed_text} | Idle Time: {metrics.idle_time_seconds:.1f}s"
            )
            return

        alert_config = _build_alert_config(args)

        if args.nmea_file is not None:
            run_nmea_demo(
                nmea_file=args.nmea_file,
                vehicle_id=args.vehicle_id if args.vehicle_id != "VEH-001" else "VEH-NMEA-01",
                output_file=args.output_file,
                alert_config=alert_config,
                clear_screen=args.clear,
            )
            return

        if args.demo_stale:
            stale_threshold = args.stale_seconds if args.stale_seconds != 30.0 else 5.0
            run_stale_demo(
                vehicle_id=args.vehicle_id,
                stale_after_seconds=stale_threshold,
                interval=args.interval,
                seed=args.seed,
                clear_screen=args.clear,
            )
            return

        if args.demo_fleet:
            csv_out, html_out = run_fleet_demo(
                csv_path=args.output_file or "data/fleet_telemetry.csv",
                html_path=args.html_output,
                interval=0.0,
                overwrite=args.overwrite,
            )
            print(f"Generated fresh 3-vehicle CSV: {csv_out}")
            print(f"Generated offline fleet HTML report: {html_out}")
            return

        if args.visualize_csv is not None:
            report_path = visualize_csv_to_html(
                args.visualize_csv,
                args.html_output,
                alert_config=alert_config,
            )
            print(f"Generated offline route visualization: {report_path}")
            return

        run_demo(
            vehicle_id=args.vehicle_id,
            steps=args.steps,
            interval=args.interval,
            seed=args.seed,
            lock_at=args.lock_at if args.lock_at > 0 else None,
            unlock_at=args.unlock_at if args.unlock_at > 0 else None,
            history_limit=args.history_limit,
            clear_screen=args.clear,
            output_file=args.output_file,
            alert_config=alert_config,
        )
    except (StorageAdapterError, TelemetryReadError, TelemetryWriteError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
