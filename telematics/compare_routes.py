"""Compare two local telemetry CSV recordings at matching timestamps."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

from telematics.acceptance import (
    AcceptanceCheckResult,
    AcceptanceReport,
    AcceptanceThresholds,
    evaluate_synchronized_samples,
    render_acceptance_report_markdown,
)
from telematics.storage import read_telemetry_csv


def _index_vehicle(path: Path, vehicle_id: str):
    records = {}
    for snapshot in read_telemetry_csv(path):
        if snapshot.record.vehicle_id != vehicle_id:
            continue
        timestamp = snapshot.record.timestamp
        if timestamp in records:
            raise ValueError(f"Duplicate timestamp {timestamp.isoformat()} in {path}.")
        records[timestamp] = snapshot
    if not records:
        raise ValueError(f"No records for vehicle {vehicle_id!r} in {path}.")
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observed", type=Path, help="Observed telemetry CSV")
    parser.add_argument("reference", type=Path, help="Independent reference telemetry CSV")
    parser.add_argument("--vehicle-id", required=True)
    parser.add_argument("--max-position-error-m", type=float, default=5.0)
    parser.add_argument("--max-abs-speed-error-kmh", type=float, default=1.5)
    parser.add_argument("--max-speed-error-pct", type=float, default=5.0)
    args = parser.parse_args()
    try:
        limits = AcceptanceThresholds(
            args.max_position_error_m, args.max_abs_speed_error_kmh, args.max_speed_error_pct
        )
        observed = _index_vehicle(args.observed, args.vehicle_id)
        reference = _index_vehicle(args.reference, args.vehicle_id)
        if observed.keys() != reference.keys():
            raise ValueError("Observed and reference timestamps must match exactly for the selected vehicle.")
        timestamps = sorted(reference)
        metrics = evaluate_synchronized_samples(
            [observed[t] for t in timestamps], [reference[t] for t in timestamps], limits
        )
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    passed = all(metric.passed for metric in metrics)
    report = AcceptanceReport(
        generated_at_utc=datetime.now(timezone.utc),
        overall_passed=passed,
        sample_metrics=metrics,
        checks=[AcceptanceCheckResult(
            name="Recorded CSV comparison",
            threshold=(f"position <= {limits.max_position_error_m} m; absolute speed <= "
                       f"{limits.max_abs_speed_error_kmh} km/h; relative speed <= "
                       f"{limits.max_speed_error_pct}% for nonzero reference"),
            observed=f"{sum(m.passed for m in metrics)}/{len(metrics)} samples passed",
            passed=passed,
        )],
    )
    print(render_acceptance_report_markdown(report), end="")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
