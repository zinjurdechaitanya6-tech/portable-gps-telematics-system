"""Local CSV persistence and reading for validated vehicle telemetry snapshots."""

import csv
from datetime import timezone
from pathlib import Path
from typing import Union

from telematics.models import EngineState, TelemetrySnapshot
from telematics.validator import ValidationError, parse_and_validate_gps


class TelemetryWriteError(OSError):
    """Raised when writing telemetry records to a local CSV file fails."""


class TelemetryReadError(ValueError):
    """Raised when reading or validating a recorded telemetry CSV file fails."""


class CSVTelemetryWriter:
    """Appends validated TelemetrySnapshot records to a local CSV file."""

    HEADERS = (
        "vehicle_id",
        "timestamp_utc",
        "latitude",
        "longitude",
        "speed_kmh",
        "engine_state",
    )

    def __init__(self, file_path: Union[str, Path]) -> None:
        if not str(file_path).strip():
            raise TelemetryWriteError("Output file path must not be empty.")
        self.file_path = Path(file_path)

    def _validate_existing_headers(self) -> None:
        """Ensure an existing non-empty CSV file has compatible headers before appending."""
        try:
            with self.file_path.open(mode="r", newline="", encoding="utf-8") as handle:
                reader = csv.reader(handle, strict=True)
                existing_header = next(reader, None)
        except (UnicodeDecodeError, csv.Error) as exc:
            raise TelemetryWriteError(
                f"Cannot append to '{self.file_path}' due to malformed or non-UTF-8 CSV content: {exc}"
            ) from exc
        if existing_header is None or tuple(existing_header) != self.HEADERS:
            raise TelemetryWriteError(
                f"Incompatible CSV headers in '{self.file_path}': "
                f"expected {list(self.HEADERS)}, got {existing_header}."
            )

    def append(self, snapshot: TelemetrySnapshot) -> None:
        """Append a single validated TelemetrySnapshot row, writing headers if needed."""
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            file_has_content = self.file_path.exists() and self.file_path.stat().st_size > 0
            if file_has_content:
                self._validate_existing_headers()

            rec = snapshot.record
            row = [
                rec.vehicle_id,
                rec.timestamp.astimezone(timezone.utc).isoformat(),
                f"{rec.latitude:.6f}",
                f"{rec.longitude:.6f}",
                f"{rec.speed_kmh:.2f}",
                snapshot.engine_state.value,
            ]
            with self.file_path.open(mode="a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if not file_has_content:
                    writer.writerow(self.HEADERS)
                writer.writerow(row)
        except OSError as exc:
            raise TelemetryWriteError(
                f"Failed to write telemetry CSV to '{self.file_path}': {exc}"
            ) from exc


def read_telemetry_csv(file_path: Union[str, Path]) -> list[TelemetrySnapshot]:
    """Read and validate telemetry snapshots from a recorded local CSV file."""
    if not str(file_path).strip():
        raise TelemetryReadError("Input CSV file path must not be empty.")
    path = Path(file_path)
    if not path.exists():
        raise TelemetryReadError(f"Telemetry CSV file not found: '{path}'.")
    if path.is_dir():
        raise TelemetryReadError(f"Expected a CSV file, but found a directory: '{path}'.")

    try:
        with path.open(mode="r", newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle, strict=True))
    except UnicodeDecodeError as exc:
        raise TelemetryReadError(
            f"Invalid UTF-8 encoding in telemetry CSV '{path}': {exc}"
        ) from exc
    except csv.Error as exc:
        raise TelemetryReadError(
            f"Malformed CSV formatting in '{path}': {exc}"
        ) from exc
    except OSError as exc:
        raise TelemetryReadError(f"Failed to read telemetry CSV '{path}': {exc}") from exc

    if not rows:
        raise TelemetryReadError(f"Telemetry CSV '{path}' is empty.")

    header = rows[0]
    if tuple(header) != CSVTelemetryWriter.HEADERS:
        raise TelemetryReadError(
            f"Invalid CSV headers in '{path}': expected {list(CSVTelemetryWriter.HEADERS)}, got {header}."
        )

    if len(rows) < 2:
        raise TelemetryReadError(f"Telemetry CSV '{path}' contains headers but no telemetry rows.")

    snapshots: list[TelemetrySnapshot] = []
    for line_num, row in enumerate(rows[1:], start=2):
        if len(row) != len(CSVTelemetryWriter.HEADERS):
            raise TelemetryReadError(
                f"Malformed CSV row at line {line_num} in '{path}': "
                f"expected {len(CSVTelemetryWriter.HEADERS)} columns, got {len(row)}."
            )
        raw_payload = {
            "vehicle_id": row[0],
            "timestamp": row[1],
            "latitude": row[2],
            "longitude": row[3],
            "speed_kmh": row[4],
        }
        try:
            record = parse_and_validate_gps(raw_payload)
        except ValidationError as exc:
            raise TelemetryReadError(
                f"Invalid telemetry data at line {line_num} in '{path}': {exc}"
            ) from exc

        engine_raw = row[5].strip()
        try:
            engine_state = EngineState(engine_raw)
        except ValueError as exc:
            raise TelemetryReadError(
                f"Invalid engine_state {engine_raw!r} at line {line_num} in '{path}'."
            ) from exc

        snapshots.append(TelemetrySnapshot(record=record, engine_state=engine_state))

    return snapshots
