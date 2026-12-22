"""Route history analytics using existing Haversine distance utilities."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from telematics.adapters import TelemetryStorageAdapter
from telematics.models import TelemetrySnapshot
from telematics.monitoring import haversine_distance_m


@dataclass(frozen=True)
class RouteAnalytics:
    """Summary metrics computed over a chronological sequence of TelemetrySnapshots."""

    vehicle_id: str
    point_count: int
    start_time: Optional[datetime]
    end_time: Optional[datetime]
    duration_seconds: float
    total_distance_m: float
    total_distance_km: float
    time_weighted_avg_speed_kmh: Optional[float]
    idle_time_seconds: float
    excluded_gap_count: int = 0


def compute_route_analytics(
    snapshots: list[TelemetrySnapshot],
    idle_speed_threshold_kmh: float = 1.0,
    max_interval_seconds: Optional[float] = 300.0,
) -> RouteAnalytics:
    """Compute total distance (Haversine), time-weighted avg speed, and idle time.

    - Single-point routes return 0.0 duration, 0.0 distance, 0.0 idle time, and None for time-weighted avg speed.
    - Duplicate timestamps (dt == 0) are skipped so zero-second intervals add no distance or weight.
    - Intervals exceeding max_interval_seconds are excluded; if no positive-duration intervals remain,
      time_weighted_avg_speed_kmh is None (unavailable).
    """
    if idle_speed_threshold_kmh < 0.0:
        raise ValueError("idle_speed_threshold_kmh cannot be negative.")
    if max_interval_seconds is not None and max_interval_seconds <= 0.0:
        raise ValueError("max_interval_seconds must be positive when provided.")
    if not snapshots:
        raise ValueError("Cannot compute route analytics from an empty snapshot list.")

    ordered = sorted(snapshots, key=lambda s: s.record.timestamp)
    vehicle_id = ordered[0].record.vehicle_id
    if any(s.record.vehicle_id != vehicle_id for s in ordered):
        raise ValueError("All snapshots passed to compute_route_analytics must share one vehicle_id.")

    if len(ordered) == 1:
        only = ordered[0]
        return RouteAnalytics(
            vehicle_id=vehicle_id,
            point_count=1,
            start_time=only.record.timestamp,
            end_time=only.record.timestamp,
            duration_seconds=0.0,
            total_distance_m=0.0,
            total_distance_km=0.0,
            time_weighted_avg_speed_kmh=None,
            idle_time_seconds=0.0,
            excluded_gap_count=0,
        )

    total_distance_m = 0.0
    total_dt = 0.0
    weighted_speed_sum = 0.0
    idle_time_seconds = 0.0
    excluded_gap_count = 0

    for prev, curr in zip(ordered, ordered[1:]):
        dt = (curr.record.timestamp - prev.record.timestamp).total_seconds()
        if dt <= 0.0:
            # Skip duplicate timestamps (zero-second intervals)
            continue
        if max_interval_seconds is not None and dt > max_interval_seconds:
            excluded_gap_count += 1
            continue
        seg_dist_m = haversine_distance_m(
            prev.record.latitude,
            prev.record.longitude,
            curr.record.latitude,
            curr.record.longitude,
        )
        total_distance_m += seg_dist_m
        total_dt += dt
        weighted_speed_sum += ((prev.record.speed_kmh + curr.record.speed_kmh) / 2.0) * dt
        if prev.record.speed_kmh <= idle_speed_threshold_kmh:
            idle_time_seconds += dt

    avg_speed: Optional[float] = round(weighted_speed_sum / total_dt, 2) if total_dt > 0.0 else None

    return RouteAnalytics(
        vehicle_id=vehicle_id,
        point_count=len(ordered),
        start_time=ordered[0].record.timestamp,
        end_time=ordered[-1].record.timestamp,
        duration_seconds=round(total_dt, 2),
        total_distance_m=round(total_distance_m, 2),
        total_distance_km=round(total_distance_m / 1000.0, 4),
        time_weighted_avg_speed_kmh=avg_speed,
        idle_time_seconds=round(idle_time_seconds, 2),
        excluded_gap_count=excluded_gap_count,
    )


def query_and_analyze_route(
    adapter: TelemetryStorageAdapter,
    vehicle_id: str,
    start_utc: datetime,
    end_utc: datetime,
    idle_speed_threshold_kmh: float = 1.0,
    max_interval_seconds: Optional[float] = 300.0,
) -> tuple[list[TelemetrySnapshot], RouteAnalytics]:
    """Query vehicle history from a storage adapter and compute route analytics."""
    history = adapter.query_history(vehicle_id=vehicle_id, start_utc=start_utc, end_utc=end_utc)
    analytics = compute_route_analytics(
        history,
        idle_speed_threshold_kmh=idle_speed_threshold_kmh,
        max_interval_seconds=max_interval_seconds,
    )
    return history, analytics
