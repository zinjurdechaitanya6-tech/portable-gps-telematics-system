"""Core data models for the simulated vehicle telematics demonstration."""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class EngineState(str, Enum):
    """Simulated engine lock state (no physical vehicle hardware connection)."""

    UNLOCKED = "UNLOCKED"
    LOCKED = "LOCKED"


@dataclass(frozen=True)
class GPSRecord:
    """Validated GPS telemetry record."""

    vehicle_id: str
    timestamp: datetime
    latitude: float
    longitude: float
    speed_kmh: float


@dataclass(frozen=True)
class TelemetrySnapshot:
    """Combined telemetry state displayed by the local monitor."""

    record: GPSRecord
    engine_state: EngineState
