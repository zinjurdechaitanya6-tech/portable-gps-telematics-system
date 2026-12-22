"""Local JSON telemetry ingestion and rule-based vehicle monitoring alerts."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import math
from typing import Any, Callable, Optional, Union

from telematics.models import EngineState, TelemetrySnapshot
from telematics.validator import ValidationError, parse_and_validate_gps


class AlertType(str, Enum):
    """Supported local monitoring alert categories."""

    OVERSPEED = "OVERSPEED"
    STALE_TELEMETRY = "STALE_TELEMETRY"
    MOVEMENT_WHILE_LOCKED = "MOVEMENT_WHILE_LOCKED"
    GEOFENCE_EXIT = "GEOFENCE_EXIT"


def haversine_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in metres between two WGS-84 coordinates."""
    earth_radius_m = 6_371_000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return earth_radius_m * c


@dataclass(frozen=True)
class GeofenceConfig:
    """Circular geofence centre and radius in metres (defaults to 200 m)."""

    center_lat: float
    center_lon: float
    radius_m: float = 200.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.center_lat) or not (-90.0 <= self.center_lat <= 90.0):
            raise ValueError("center_lat must be a finite latitude in [-90.0, 90.0].")
        if not math.isfinite(self.center_lon) or not (-180.0 <= self.center_lon <= 180.0):
            raise ValueError("center_lon must be a finite longitude in [-180.0, 180.0].")
        if not math.isfinite(self.radius_m) or self.radius_m <= 0.0:
            raise ValueError("radius_m must be a positive finite number.")


@dataclass(frozen=True)
class AlertConfig:
    """Configurable thresholds for local vehicle monitoring alerts."""

    overspeed_kmh: float = 80.0
    stale_after_seconds: float = 30.0
    locked_speed_tolerance_kmh: float = 0.0
    coordinate_tolerance_deg: float = 1e-6
    default_geofence: Optional[GeofenceConfig] = None
    geofences_by_vehicle: Optional[dict[str, GeofenceConfig]] = None

    def __post_init__(self) -> None:
        if self.overspeed_kmh <= 0.0:
            raise ValueError("overspeed_kmh must be positive.")
        if self.stale_after_seconds <= 0.0:
            raise ValueError("stale_after_seconds must be positive.")
        if self.locked_speed_tolerance_kmh < 0.0:
            raise ValueError("locked_speed_tolerance_kmh cannot be negative.")
        if self.coordinate_tolerance_deg < 0.0:
            raise ValueError("coordinate_tolerance_deg cannot be negative.")


@dataclass(frozen=True)
class AlertEvent:
    """Structured alert raised for a specific vehicle."""

    vehicle_id: str
    alert_type: AlertType
    message: str
    timestamp: datetime


def ingest_telemetry_json(
    raw: Union[str, dict[str, Any]],
    default_engine_state: EngineState = EngineState.UNLOCKED,
) -> TelemetrySnapshot:
    """Parse and validate a local JSON/dict telemetry payload into a TelemetrySnapshot."""
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Invalid JSON payload: {exc.msg}.") from exc
    elif isinstance(raw, dict):
        payload = raw
    else:
        raise ValidationError(f"Expected dict or JSON string, got {type(raw).__name__}.")

    if not isinstance(payload, dict):
        raise ValidationError("JSON payload must decode to an object.")

    record = parse_and_validate_gps(payload)

    state_key = (
        "ignition_state"
        if "ignition_state" in payload
        else "engine_state"
        if "engine_state" in payload
        else None
    )
    if state_key is None:
        engine_state = default_engine_state
    else:
        raw_state = payload[state_key]
        if not isinstance(raw_state, str):
            raise ValidationError(f"Field '{state_key}' must be a string ('LOCKED' or 'UNLOCKED').")
        try:
            engine_state = EngineState(raw_state.strip().upper())
        except ValueError as exc:
            raise ValidationError(
                f"Invalid {state_key} {raw_state!r}; expected 'LOCKED' or 'UNLOCKED'."
            ) from exc

    return TelemetrySnapshot(record=record, engine_state=engine_state)


class VehicleMonitor:
    """Tracks the latest reading and active alerts independently for each vehicle."""

    def __init__(
        self,
        config: Optional[AlertConfig] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.config = config or AlertConfig()
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self._latest_by_vehicle: dict[str, TelemetrySnapshot] = {}
        self._alerts_by_vehicle: dict[str, list[AlertEvent]] = {}
        self._geofences_by_vehicle: dict[str, GeofenceConfig] = dict(
            self.config.geofences_by_vehicle or {}
        )

    def set_geofence(
        self,
        vehicle_id: str,
        geofence: Optional[GeofenceConfig],
        now: Optional[datetime] = None,
    ) -> list[AlertEvent]:
        """Assign or clear an independent geofence and re-evaluate the vehicle's latest reading."""
        if geofence is None:
            self._geofences_by_vehicle.pop(vehicle_id, None)
        else:
            self._geofences_by_vehicle[vehicle_id] = geofence

        latest = self._latest_by_vehicle.get(vehicle_id)
        if latest is None:
            return []

        ref_time = self._resolve_time(now)
        non_geofence_alerts = [
            a
            for a in self._alerts_by_vehicle.get(vehicle_id, [])
            if a.alert_type != AlertType.GEOFENCE_EXIT
        ]
        active_geofence = self.geofence_for(vehicle_id)
        if active_geofence is not None:
            distance_m = haversine_distance_m(
                active_geofence.center_lat,
                active_geofence.center_lon,
                latest.record.latitude,
                latest.record.longitude,
            )
            if distance_m > active_geofence.radius_m:
                non_geofence_alerts.append(
                    AlertEvent(
                        vehicle_id=vehicle_id,
                        alert_type=AlertType.GEOFENCE_EXIT,
                        message=(
                            f"Distance {distance_m:.1f}m exceeds geofence radius "
                            f"{active_geofence.radius_m:.1f}m."
                        ),
                        timestamp=ref_time,
                    )
                )
        self._alerts_by_vehicle[vehicle_id] = non_geofence_alerts
        return list(non_geofence_alerts)

    def geofence_for(self, vehicle_id: str) -> Optional[GeofenceConfig]:
        """Return the active geofence for a vehicle (per-vehicle override or default)."""
        return self._geofences_by_vehicle.get(vehicle_id, self.config.default_geofence)

    def _resolve_time(self, now: Optional[datetime] = None) -> datetime:
        """Return a UTC-aware reference timestamp from explicit argument or injected clock."""
        dt = now if now is not None else self._clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _evaluate_alerts(
        self,
        snapshot: TelemetrySnapshot,
        previous: Optional[TelemetrySnapshot],
        reference_time: datetime,
    ) -> list[AlertEvent]:
        """Evaluate overspeed, stale telemetry, and movement-while-locked rules."""
        rec = snapshot.record
        alerts: list[AlertEvent] = []

        if rec.speed_kmh > self.config.overspeed_kmh:
            alerts.append(
                AlertEvent(
                    vehicle_id=rec.vehicle_id,
                    alert_type=AlertType.OVERSPEED,
                    message=f"Speed {rec.speed_kmh:.2f} km/h exceeds limit {self.config.overspeed_kmh:.2f} km/h.",
                    timestamp=reference_time,
                )
            )

        age_seconds = (reference_time - rec.timestamp).total_seconds()
        if age_seconds > self.config.stale_after_seconds:
            alerts.append(
                AlertEvent(
                    vehicle_id=rec.vehicle_id,
                    alert_type=AlertType.STALE_TELEMETRY,
                    message=f"Telemetry is stale ({age_seconds:.1f}s > {self.config.stale_after_seconds:.1f}s).",
                    timestamp=reference_time,
                )
            )

        if snapshot.engine_state == EngineState.LOCKED:
            moved_coords = False
            if previous is not None:
                d_lat = abs(rec.latitude - previous.record.latitude)
                d_lon = abs(rec.longitude - previous.record.longitude)
                moved_coords = (
                    d_lat > self.config.coordinate_tolerance_deg
                    or d_lon > self.config.coordinate_tolerance_deg
                )
            if rec.speed_kmh > self.config.locked_speed_tolerance_kmh or moved_coords:
                alerts.append(
                    AlertEvent(
                        vehicle_id=rec.vehicle_id,
                        alert_type=AlertType.MOVEMENT_WHILE_LOCKED,
                        message=(
                            f"Movement detected while simulated state is LOCKED "
                            f"(speed={rec.speed_kmh:.2f} km/h, coords_changed={moved_coords})."
                        ),
                        timestamp=reference_time,
                    )
                )

        geofence = self.geofence_for(rec.vehicle_id)
        if geofence is not None:
            distance_m = haversine_distance_m(
                geofence.center_lat,
                geofence.center_lon,
                rec.latitude,
                rec.longitude,
            )
            if distance_m > geofence.radius_m:
                alerts.append(
                    AlertEvent(
                        vehicle_id=rec.vehicle_id,
                        alert_type=AlertType.GEOFENCE_EXIT,
                        message=(
                            f"Distance {distance_m:.1f}m exceeds geofence radius "
                            f"{geofence.radius_m:.1f}m."
                        ),
                        timestamp=reference_time,
                    )
                )

        return alerts

    def ingest(
        self,
        raw: Union[str, dict[str, Any]],
        now: Optional[datetime] = None,
        default_engine_state: EngineState = EngineState.UNLOCKED,
    ) -> tuple[TelemetrySnapshot, list[AlertEvent]]:
        """Ingest and validate telemetry for a vehicle, updating its latest state and alerts."""
        snapshot = ingest_telemetry_json(raw, default_engine_state=default_engine_state)
        ref_time = self._resolve_time(now)
        vid = snapshot.record.vehicle_id
        previous = self._latest_by_vehicle.get(vid)
        alerts = self._evaluate_alerts(snapshot, previous, ref_time)
        self._latest_by_vehicle[vid] = snapshot
        self._alerts_by_vehicle[vid] = alerts
        self.check_stale(now=ref_time)
        return snapshot, list(self._alerts_by_vehicle[vid])

    def check_stale(self, now: Optional[datetime] = None) -> dict[str, list[AlertEvent]]:
        """Re-evaluate stale telemetry across all tracked vehicles at reference time."""
        ref_time = self._resolve_time(now)
        for vid, snapshot in self._latest_by_vehicle.items():
            existing_non_stale = [
                a for a in self._alerts_by_vehicle.get(vid, []) if a.alert_type != AlertType.STALE_TELEMETRY
            ]
            age_seconds = (ref_time - snapshot.record.timestamp).total_seconds()
            if age_seconds > self.config.stale_after_seconds:
                existing_non_stale.append(
                    AlertEvent(
                        vehicle_id=vid,
                        alert_type=AlertType.STALE_TELEMETRY,
                        message=f"Telemetry is stale ({age_seconds:.1f}s > {self.config.stale_after_seconds:.1f}s).",
                        timestamp=ref_time,
                    )
                )
            self._alerts_by_vehicle[vid] = existing_non_stale
        return {vid: list(alerts) for vid, alerts in self._alerts_by_vehicle.items()}

    def latest_for(self, vehicle_id: str) -> Optional[TelemetrySnapshot]:
        """Return the latest validated TelemetrySnapshot for a vehicle, or None."""
        return self._latest_by_vehicle.get(vehicle_id)

    def alerts_for(self, vehicle_id: str, now: Optional[datetime] = None) -> list[AlertEvent]:
        """Refresh stale state and return a copy of active alerts for a vehicle."""
        self.check_stale(now=now)
        return list(self._alerts_by_vehicle.get(vehicle_id, []))

    def all_latest(self) -> dict[str, TelemetrySnapshot]:
        """Return a mapping of vehicle_id -> latest TelemetrySnapshot."""
        return dict(self._latest_by_vehicle)

    def all_alerts(self, now: Optional[datetime] = None) -> dict[str, list[AlertEvent]]:
        """Refresh stale state and return a mapping of vehicle_id -> active AlertEvent list."""
        return self.check_stale(now=now)
