"""Offline GPS NMEA-0183 sentence parsing into the local telemetry format."""

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Union

from telematics.models import EngineState
from telematics.validator import ValidationError


class NMEAError(ValidationError):
    """Base error for NMEA-0183 sentence parsing failures."""


class NMEAChecksumError(NMEAError):
    """Raised when an NMEA sentence fails XOR checksum verification."""


class NMEAMissingFixError(NMEAError):
    """Raised when an NMEA sentence indicates no valid GPS fix."""


class NMEAParseError(NMEAError):
    """Raised when an NMEA sentence is malformed or cannot be converted."""


def compute_nmea_checksum(body: str) -> str:
    """Compute the two-digit uppercase hex XOR checksum for an NMEA sentence body."""
    value = 0
    for ch in body:
        value ^= ord(ch)
    return f"{value:02X}"


def verify_nmea_checksum(sentence: str) -> str:
    """Verify NMEA '$' framing and '*HH' XOR checksum, returning the inner body."""
    if not isinstance(sentence, str):
        raise NMEAParseError(f"Expected NMEA string, got {type(sentence).__name__}.")
    raw = sentence.strip()
    if not raw.startswith("$"):
        raise NMEAParseError(f"Malformed NMEA sentence (must start with '$'): {raw!r}.")
    if "*" not in raw:
        raise NMEAParseError(f"Malformed NMEA sentence (missing '*CS' checksum): {raw!r}.")

    body_part, checksum_part = raw[1:].rsplit("*", 1)
    if len(checksum_part) != 2:
        raise NMEAParseError(f"Malformed NMEA checksum length in {raw!r}.")
    try:
        expected = int(checksum_part, 16)
    except ValueError as exc:
        raise NMEAParseError(f"Non-hexadecimal NMEA checksum {checksum_part!r} in {raw!r}.") from exc

    actual = int(compute_nmea_checksum(body_part), 16)
    if actual != expected:
        raise NMEAChecksumError(
            f"NMEA checksum mismatch: expected {actual:02X}, got {expected:02X} in {raw!r}."
        )
    return body_part


def _parse_nmea_coord(coord_str: str, hemisphere: str, is_latitude: bool) -> float:
    """Convert NMEA ddmm.mmmm / dddmm.mmmm coordinate and hemisphere to decimal degrees."""
    deg_digits = 2 if is_latitude else 3
    valid_hemis = ("N", "S") if is_latitude else ("E", "W")
    if not coord_str or len(coord_str) < deg_digits + 2:
        raise NMEAParseError(f"Malformed NMEA coordinate {coord_str!r}.")
    if hemisphere not in valid_hemis:
        raise NMEAParseError(f"Invalid NMEA hemisphere {hemisphere!r} for coordinate.")

    try:
        degrees = int(coord_str[:deg_digits])
        minutes = float(coord_str[deg_digits:])
    except ValueError as exc:
        raise NMEAParseError(f"Non-numeric NMEA coordinate {coord_str!r}.") from exc

    if not math.isfinite(minutes) or not (0.0 <= minutes < 60.0):
        raise NMEAParseError(f"NMEA coordinate minutes out of range: {minutes!r}.")

    decimal = degrees + (minutes / 60.0)
    if hemisphere in ("S", "W"):
        decimal = -decimal

    limit = 90.0 if is_latitude else 180.0
    if not (-limit <= decimal <= limit):
        raise NMEAParseError(f"NMEA coordinate {decimal} out of range [-{limit}, {limit}].")
    return decimal


def _parse_nmea_utc_datetime(time_str: str, date_str: str) -> datetime:
    """Parse NMEA UTC time (hhmmss[.sss]) and date (ddmmyy) into a UTC datetime."""
    if not time_str or len(time_str) < 6 or not date_str or len(date_str) != 6:
        raise NMEAParseError(f"Malformed NMEA UTC time/date: time={time_str!r}, date={date_str!r}.")
    try:
        hour = int(time_str[0:2])
        minute = int(time_str[2:4])
        sec_float = float(time_str[4:])
        if not math.isfinite(sec_float) or not (0.0 <= sec_float < 60.0):
            raise ValueError("seconds out of range")
        second = int(sec_float)
        microsecond = int(round((sec_float - second) * 1_000_000))
        if microsecond >= 1_000_000:
            microsecond = 999_999

        day = int(date_str[0:2])
        month = int(date_str[2:4])
        yy = int(date_str[4:6])
        year = 2000 + yy if yy < 80 else 1900 + yy
        return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc)
    except ValueError as exc:
        raise NMEAParseError(
            f"Invalid NMEA UTC time/date: time={time_str!r}, date={date_str!r}."
        ) from exc


def parse_rmc_to_telemetry(
    sentence: str,
    vehicle_id: str = "VEH-NMEA-01",
    ignition_state: EngineState = EngineState.UNLOCKED,
) -> dict[str, Any]:
    """Parse an NMEA RMC sentence into the project's JSON-compatible telemetry dict."""
    if not isinstance(vehicle_id, str) or not vehicle_id.strip():
        raise NMEAParseError("vehicle_id must be a non-empty string.")

    body = verify_nmea_checksum(sentence)
    fields = body.split(",")
    if len(fields) < 10 or not fields[0].endswith("RMC"):
        raise NMEAParseError(f"Unsupported or malformed NMEA RMC sentence: {sentence.strip()!r}.")

    status = fields[2].strip().upper()
    if status == "V" or status == "":
        raise NMEAMissingFixError(f"NMEA RMC sentence has no valid GPS fix (status={status!r}).")
    if status != "A":
        raise NMEAParseError(f"Invalid NMEA RMC status {status!r}; expected 'A' or 'V'.")

    timestamp = _parse_nmea_utc_datetime(fields[1].strip(), fields[9].strip())
    latitude = _parse_nmea_coord(fields[3].strip(), fields[4].strip().upper(), is_latitude=True)
    longitude = _parse_nmea_coord(fields[5].strip(), fields[6].strip().upper(), is_latitude=False)

    speed_raw = fields[7].strip()
    if speed_raw == "":
        raise NMEAParseError("Missing NMEA speed over ground (knots); unknown speed cannot be treated as 0.0.")
    try:
        knots = float(speed_raw)
    except ValueError as exc:
        raise NMEAParseError(f"Malformed NMEA speed in knots: {speed_raw!r}.") from exc
    if not math.isfinite(knots) or knots < 0.0:
        raise NMEAParseError(f"Invalid NMEA speed in knots: {knots!r}.")
    speed_kmh = knots * 1.852

    return {
        "vehicle_id": vehicle_id.strip(),
        "timestamp": timestamp.isoformat(),
        "latitude": round(latitude, 6),
        "longitude": round(longitude, 6),
        "speed_kmh": round(speed_kmh, 2),
        "ignition_state": ignition_state.value,
        "source": "nmea_offline",
    }


def load_nmea_file(
    file_path: Union[str, Path],
    vehicle_id: str = "VEH-NMEA-01",
    ignition_state: EngineState = EngineState.UNLOCKED,
    skip_invalid: bool = False,
) -> list[dict[str, Any]]:
    """Load and parse NMEA RMC sentences from a local file into telemetry dicts."""
    if not str(file_path).strip():
        raise NMEAParseError("NMEA file path must not be empty.")
    path = Path(file_path)
    if not path.exists():
        raise NMEAParseError(f"NMEA file not found: '{path}'.")
    if path.is_dir():
        raise NMEAParseError(f"Expected an NMEA file, found directory: '{path}'.")

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise NMEAParseError(f"Failed to read NMEA file '{path}': {exc}") from exc

    records: list[dict[str, Any]] = []
    for line_num, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            records.append(
                parse_rmc_to_telemetry(
                    stripped,
                    vehicle_id=vehicle_id,
                    ignition_state=ignition_state,
                )
            )
        except NMEAError as exc:
            if skip_invalid:
                continue
            raise type(exc)(f"Line {line_num} in '{path}': {exc}") from exc

    if not records:
        raise NMEAParseError(f"No valid NMEA RMC telemetry sentences found in '{path}'.")
    return records
