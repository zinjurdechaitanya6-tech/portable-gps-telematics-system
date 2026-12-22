"""Storage adapter interface and local / InfluxDB v2.x implementations."""

from abc import ABC, abstractmethod
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from typing import Any, Callable, Optional, Union
import urllib.error
import urllib.request

from telematics.models import EngineState, TelemetrySnapshot
from telematics.storage import CSVTelemetryWriter, read_telemetry_csv
from telematics.validator import parse_and_validate_gps


class StorageAdapterError(RuntimeError):
    """Raised when a telemetry storage adapter write or query fails."""


def _ensure_utc(dt: datetime, name: str) -> datetime:
    """Validate that dt is timezone-aware and normalize to UTC."""
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise ValueError(f"'{name}' must be a timezone-aware datetime.")
    return dt.astimezone(timezone.utc)


class TelemetryStorageAdapter(ABC):
    """Abstract storage adapter interface for validated vehicle telemetry."""

    @abstractmethod
    def write_snapshot(self, snapshot: TelemetrySnapshot) -> None:
        """Persist a validated TelemetrySnapshot."""

    @abstractmethod
    def query_history(
        self,
        vehicle_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[TelemetrySnapshot]:
        """Query validated telemetry for vehicle_id within [start_utc, end_utc]."""


class InMemoryTelemetryAdapter(TelemetryStorageAdapter):
    """Simulated in-memory storage adapter for offline testing and analytics."""

    def __init__(self, initial_snapshots: Optional[list[TelemetrySnapshot]] = None) -> None:
        self._records: list[TelemetrySnapshot] = list(initial_snapshots or [])

    def write_snapshot(self, snapshot: TelemetrySnapshot) -> None:
        self._records.append(snapshot)

    def query_history(
        self,
        vehicle_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[TelemetrySnapshot]:
        start = _ensure_utc(start_utc, "start_utc")
        end = _ensure_utc(end_utc, "end_utc")
        if start > end:
            raise ValueError("start_utc must be <= end_utc.")
        matches = [
            s
            for s in self._records
            if s.record.vehicle_id == vehicle_id
            and start <= s.record.timestamp.astimezone(timezone.utc) <= end
        ]
        return sorted(matches, key=lambda s: s.record.timestamp)


class CSVTelemetryAdapter(TelemetryStorageAdapter):
    """Storage adapter backed by local CSV files (preserving CSVTelemetryWriter)."""

    def __init__(self, file_path: Union[str, Path]) -> None:
        self.file_path = Path(file_path)
        self._writer = CSVTelemetryWriter(self.file_path)

    def write_snapshot(self, snapshot: TelemetrySnapshot) -> None:
        self._writer.append(snapshot)

    def query_history(
        self,
        vehicle_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[TelemetrySnapshot]:
        start = _ensure_utc(start_utc, "start_utc")
        end = _ensure_utc(end_utc, "end_utc")
        if start > end:
            raise ValueError("start_utc must be <= end_utc.")
        all_snaps = read_telemetry_csv(self.file_path)
        matches = [
            s
            for s in all_snaps
            if s.record.vehicle_id == vehicle_id
            and start <= s.record.timestamp.astimezone(timezone.utc) <= end
        ]
        return sorted(matches, key=lambda s: s.record.timestamp)


def _escape_lp_tag(value: str) -> str:
    """Escape commas, equals signs, and spaces for InfluxDB Line Protocol tags."""
    return value.replace("\\", "\\\\").replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ ")


class InfluxDBTelemetryAdapter(TelemetryStorageAdapter):
    """InfluxDB v2.x HTTP API storage adapter (Line Protocol write + Flux query).

    Supported Version: InfluxDB 2.x (v2.0 - v2.7) via /api/v2/write and /api/v2/query.
    """

    SUPPORTED_VERSION = "InfluxDB 2.x (v2.0 - v2.7)"

    def __init__(
        self,
        url: str,
        org: str,
        bucket: str,
        token: str,
        measurement: str = "vehicle_telemetry",
        timeout_seconds: float = 10.0,
        request_fn: Optional[Callable[[urllib.request.Request, float], bytes]] = None,
    ) -> None:
        if not url.strip() or not org.strip() or not bucket.strip() or not token.strip():
            raise ValueError("url, org, bucket, and token must be non-empty strings.")
        self.url = url.rstrip("/")
        self.org = org.strip()
        self.bucket = bucket.strip()
        self.token = token.strip()
        self.measurement = measurement.strip() or "vehicle_telemetry"
        self.timeout_seconds = timeout_seconds
        self._request_fn = request_fn or self._default_request

    @staticmethod
    def _default_request(req: urllib.request.Request, timeout: float) -> bytes:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def to_line_protocol(self, snapshot: TelemetrySnapshot) -> str:
        """Format a TelemetrySnapshot as an InfluxDB v2 Line Protocol record."""
        rec = snapshot.record
        ts_ns = int(rec.timestamp.astimezone(timezone.utc).timestamp() * 1_000_000_000)
        tag_vid = _escape_lp_tag(rec.vehicle_id)
        state_escaped = snapshot.engine_state.value.replace('"', '\\"')
        return (
            f"{self.measurement},vehicle_id={tag_vid} "
            f"latitude={rec.latitude:.6f},longitude={rec.longitude:.6f},"
            f'speed_kmh={rec.speed_kmh:.2f},engine_state="{state_escaped}" '
            f"{ts_ns}"
        )

    def build_flux_query(
        self,
        vehicle_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> str:
        """Build a Flux query for vehicle_id over [start_utc, end_utc]."""
        start = _ensure_utc(start_utc, "start_utc")
        end = _ensure_utc(end_utc, "end_utc")
        if start > end:
            raise ValueError("start_utc must be <= end_utc.")
        safe_bucket = self.bucket.replace('"', '\\"')
        safe_meas = self.measurement.replace('"', '\\"')
        safe_vid = vehicle_id.replace('"', '\\"')
        return (
            f'from(bucket: "{safe_bucket}")\n'
            f'  |> range(start: {start.isoformat()}, stop: {end.isoformat()})\n'
            f'  |> filter(fn: (r) => r._measurement == "{safe_meas}" and r.vehicle_id == "{safe_vid}")\n'
            f'  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")\n'
            f'  |> sort(columns: ["_time"])'
        )

    def write_snapshot(self, snapshot: TelemetrySnapshot) -> None:
        endpoint = f"{self.url}/api/v2/write?org={self.org}&bucket={self.bucket}&precision=ns"
        body = self.to_line_protocol(snapshot).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Token {self.token}",
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
        try:
            self._request_fn(req, self.timeout_seconds)
        except (urllib.error.URLError, OSError) as exc:
            raise StorageAdapterError(f"InfluxDB v2 write failed: {exc}") from exc

    def query_history(
        self,
        vehicle_id: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[TelemetrySnapshot]:
        flux = self.build_flux_query(vehicle_id, start_utc, end_utc)
        endpoint = f"{self.url}/api/v2/query?org={self.org}"
        body = json.dumps({"query": flux, "type": "flux"}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Token {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/csv",
            },
        )
        try:
            raw_bytes = self._request_fn(req, self.timeout_seconds)
        except (urllib.error.URLError, OSError) as exc:
            raise StorageAdapterError(f"InfluxDB v2 query failed: {exc}") from exc

        return self._parse_flux_csv(raw_bytes.decode("utf-8"))

    @staticmethod
    def _parse_flux_csv(csv_text: str) -> list[TelemetrySnapshot]:
        """Parse InfluxDB v2 annotated Flux CSV query response into TelemetrySnapshots."""
        snapshots: list[TelemetrySnapshot] = []
        lines = [line for line in csv_text.splitlines() if line.strip() and not line.startswith("#")]
        if not lines:
            return snapshots

        reader = csv.DictReader(io.StringIO("\n".join(lines)))
        for row in reader:
            if not row.get("_time") or row.get("_time") == "_time":
                continue
            record = parse_and_validate_gps(
                {
                    "vehicle_id": row["vehicle_id"],
                    "timestamp": row["_time"],
                    "latitude": row["latitude"],
                    "longitude": row["longitude"],
                    "speed_kmh": row["speed_kmh"],
                }
            )
            engine_state = EngineState(row.get("engine_state", "UNLOCKED").strip().upper())
            snapshots.append(TelemetrySnapshot(record=record, engine_state=engine_state))

        return sorted(snapshots, key=lambda s: s.record.timestamp)
