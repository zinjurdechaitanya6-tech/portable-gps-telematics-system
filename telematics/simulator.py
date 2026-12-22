"""Local GPS telemetry simulator for vehicle telematics demonstration."""

from datetime import datetime, timedelta, timezone
import math
import random
from typing import Any, Optional

from telematics.models import EngineState


class GPSSimulator:
    """Generates simulated raw GPS telemetry payloads for a single vehicle."""

    def __init__(
        self,
        vehicle_id: str = "VEH-001",
        latitude: float = 12.9716,
        longitude: float = 77.5946,
        speed_kmh: float = 36.0,
        heading_deg: float = 45.0,
        seed: Optional[int] = None,
        start_time: Optional[datetime] = None,
    ) -> None:
        if not vehicle_id or not vehicle_id.strip():
            raise ValueError("vehicle_id must be a non-empty string.")
        if not (-90.0 <= latitude <= 90.0):
            raise ValueError("latitude must be in [-90.0, 90.0].")
        if not (-180.0 <= longitude <= 180.0):
            raise ValueError("longitude must be in [-180.0, 180.0].")
        if speed_kmh < 0.0:
            raise ValueError("speed_kmh cannot be negative.")

        self.vehicle_id = vehicle_id.strip()
        self.latitude = float(latitude)
        self.longitude = float(longitude)
        self.base_speed_kmh = float(speed_kmh)
        self.current_speed_kmh = float(speed_kmh)
        self.heading_deg = float(heading_deg) % 360.0
        self._rng = random.Random(seed)
        self._current_time = (
            start_time.astimezone(timezone.utc)
            if start_time is not None
            else datetime.now(timezone.utc)
        )

    def step(
        self,
        dt_seconds: float = 1.0,
        engine_state: EngineState = EngineState.UNLOCKED,
    ) -> dict[str, Any]:
        """Advance simulation by dt_seconds and return a raw GPS payload dict."""
        if dt_seconds <= 0.0:
            raise ValueError("dt_seconds must be positive.")

        self._current_time = self._current_time + timedelta(seconds=dt_seconds)

        if engine_state == EngineState.LOCKED:
            self.current_speed_kmh = 0.0
        else:
            delta_speed = self._rng.uniform(-2.5, 2.5)
            self.current_speed_kmh = max(5.0, min(120.0, self.base_speed_kmh + delta_speed))
            self.heading_deg = (self.heading_deg + self._rng.uniform(-5.0, 5.0)) % 360.0

            distance_km = self.current_speed_kmh * (dt_seconds / 3600.0)
            heading_rad = math.radians(self.heading_deg)

            # Approximate degree offsets using spherical Earth radius (6371 km)
            delta_lat = (distance_km / 6371.0) * math.degrees(math.cos(heading_rad))
            cos_lat = max(0.01, math.cos(math.radians(self.latitude)))
            delta_lon = (distance_km / (6371.0 * cos_lat)) * math.degrees(math.sin(heading_rad))

            self.latitude = max(-90.0, min(90.0, self.latitude + delta_lat))
            raw_lon = self.longitude + delta_lon
            self.longitude = ((raw_lon + 180.0) % 360.0) - 180.0

        return {
            "vehicle_id": self.vehicle_id,
            "timestamp": self._current_time.isoformat(),
            "latitude": round(self.latitude, 6),
            "longitude": round(self.longitude, 6),
            "speed_kmh": round(self.current_speed_kmh, 2),
        }
