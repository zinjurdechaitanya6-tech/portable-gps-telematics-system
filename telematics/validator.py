"""GPS telemetry record parsing and validation."""

from datetime import datetime, timezone
import json
import math
from typing import Any, Union

from telematics.models import GPSRecord


class ValidationError(ValueError):
    """Raised when a raw GPS telemetry payload fails parsing or validation."""


def _parse_finite_float(value: Any, field_name: str) -> float:
    """Convert value to a finite float, rejecting booleans, NaN, and Inf."""
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"Field '{field_name}' must be a finite number, got {type(value).__name__}.")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Field '{field_name}' must be a finite number, got {value!r}.") from exc
    if not math.isfinite(numeric):
        raise ValidationError(f"Field '{field_name}' must be finite, got {value!r}.")
    return numeric


def _parse_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp string or datetime into a UTC-aware datetime."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValidationError("Field 'timestamp' must be a non-empty ISO-8601 string.")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValidationError(f"Invalid ISO-8601 timestamp: {value!r}.") from exc
    else:
        raise ValidationError(f"Field 'timestamp' must be an ISO-8601 string or datetime, got {type(value).__name__}.")

    if dt.tzinfo is None:
        raise ValidationError("Field 'timestamp' must include timezone information (e.g. 'Z' or '+00:00').")
    return dt.astimezone(timezone.utc)


def parse_and_validate_gps(raw: Union[dict[str, Any], str]) -> GPSRecord:
    """Parse and validate a raw GPS payload (dict or JSON string) into a GPSRecord."""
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

    required_fields = ("vehicle_id", "timestamp", "latitude", "longitude")
    for field in required_fields:
        if field not in payload:
            raise ValidationError(f"Missing required field: '{field}'.")

    speed_key = "speed_kmh" if "speed_kmh" in payload else "speed" if "speed" in payload else None
    if speed_key is None:
        raise ValidationError("Missing required field: 'speed_kmh' (or 'speed').")

    vehicle_id_raw = payload["vehicle_id"]
    if not isinstance(vehicle_id_raw, str) or not vehicle_id_raw.strip():
        raise ValidationError("Field 'vehicle_id' must be a non-empty string.")
    vehicle_id = vehicle_id_raw.strip()

    timestamp = _parse_timestamp(payload["timestamp"])
    latitude = _parse_finite_float(payload["latitude"], "latitude")
    longitude = _parse_finite_float(payload["longitude"], "longitude")
    speed_kmh = _parse_finite_float(payload[speed_key], speed_key)

    if not (-90.0 <= latitude <= 90.0):
        raise ValidationError(f"Latitude {latitude} out of valid range [-90.0, 90.0].")
    if not (-180.0 <= longitude <= 180.0):
        raise ValidationError(f"Longitude {longitude} out of valid range [-180.0, 180.0].")
    if speed_kmh < 0.0:
        raise ValidationError(f"Speed {speed_kmh} cannot be negative.")

    return GPSRecord(
        vehicle_id=vehicle_id,
        timestamp=timestamp,
        latitude=latitude,
        longitude=longitude,
        speed_kmh=speed_kmh,
    )
