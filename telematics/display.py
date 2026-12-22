"""Local console display for simulated vehicle position and update history."""

from collections import deque
import sys
from typing import Optional, TextIO

from telematics.models import TelemetrySnapshot
from telematics.monitoring import AlertEvent
from telematics.notifications import NotificationRecord


class LocalTelemetryDisplay:
    """Stores telemetry history and formats a local console status view."""

    def __init__(self, max_history: int = 50) -> None:
        if max_history <= 0:
            raise ValueError("max_history must be positive.")
        self._history: deque[TelemetrySnapshot] = deque(maxlen=max_history)
        self._total_updates: int = 0
        self._alerts_by_vehicle: dict[str, list[AlertEvent]] = {}
        self._notifications: list[NotificationRecord] = []

    def set_alerts(self, alerts_by_vehicle: dict[str, list[AlertEvent]]) -> None:
        """Update the active alerts displayed in the local dashboard."""
        self._alerts_by_vehicle = {
            vid: list(alerts) for vid, alerts in alerts_by_vehicle.items() if alerts
        }

    def set_notifications(self, notifications: list[NotificationRecord]) -> None:
        """Update the simulated notification history displayed in the local dashboard."""
        self._notifications = list(notifications)

    @property
    def total_updates(self) -> int:
        """Total number of telemetry updates recorded."""
        return self._total_updates

    @property
    def latest(self) -> Optional[TelemetrySnapshot]:
        """Return the most recently recorded snapshot, or None if empty."""
        return self._history[-1] if self._history else None

    @property
    def history(self) -> list[TelemetrySnapshot]:
        """Return a list of recorded snapshots in chronological order."""
        return list(self._history)

    def record(self, snapshot: TelemetrySnapshot) -> None:
        """Append a validated telemetry snapshot to the local display history."""
        self._history.append(snapshot)
        self._total_updates += 1

    def render(self, history_limit: int = 10) -> str:
        """Render the latest vehicle position and update history as text."""
        if history_limit <= 0:
            raise ValueError("history_limit must be positive.")

        lines = [
            "=" * 76,
            "VEHICLE TELEMATICS DASHBOARD (LOCAL SIMULATION - NO PHYSICAL HARDWARE)",
            "=" * 76,
        ]

        if not self._history:
            lines.append("No telemetry updates recorded yet.")
            lines.append("=" * 76)
            return "\n".join(lines)

        latest = self._history[-1]
        rec = latest.record
        shown_count = min(history_limit, len(self._history))
        lines.extend(
            [
                "LATEST POSITION & STATUS",
                f"  Vehicle ID   : {rec.vehicle_id}",
                f"  Timestamp    : {rec.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}",
                f"  Latitude     : {rec.latitude:.6f}",
                f"  Longitude    : {rec.longitude:.6f}",
                f"  Speed        : {rec.speed_kmh:.2f} km/h",
                f"  Engine State : {latest.engine_state.value} (simulated)",
                "-" * 76,
                f"UPDATE HISTORY (latest {shown_count} of {self._total_updates} total)",
                f"  {'#':<4} {'Timestamp (UTC)':<21} {'Lat':<11} {'Lon':<12} {'Speed':<10} {'Engine'}",
            ]
        )

        recent = list(self._history)[-history_limit:]
        start_index = self._total_updates - len(recent) + 1
        for idx, snap in enumerate(recent, start=start_index):
            r = snap.record
            ts_str = r.timestamp.strftime("%Y-%m-%d %H:%M:%S")
            lines.append(
                f"  {idx:<4} {ts_str:<21} {r.latitude:<11.6f} {r.longitude:<12.6f} "
                f"{r.speed_kmh:<10.2f} {snap.engine_state.value}"
            )

        lines.append("-" * 76)
        lines.append("ACTIVE ALERTS")
        if not self._alerts_by_vehicle:
            lines.append("  None")
        else:
            for vid in sorted(self._alerts_by_vehicle):
                for alert in self._alerts_by_vehicle[vid]:
                    lines.append(f"  [{vid}] {alert.alert_type.value}: {alert.message}")

        lines.append("-" * 76)
        lines.append(f"NOTIFICATION HISTORY (SIMULATED LOCAL - {len(self._notifications)} total)")
        if not self._notifications:
            lines.append("  None")
        else:
            for item in self._notifications[-history_limit:]:
                ts_str = item.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
                lines.append(f"  [{ts_str}] {item.status} ({item.channel}): {item.subject}")

        lines.append("=" * 76)
        return "\n".join(lines)

    def show(
        self,
        history_limit: int = 10,
        clear_screen: bool = False,
        stream: Optional[TextIO] = None,
    ) -> None:
        """Print the rendered telemetry display to the target output stream."""
        target = stream if stream is not None else sys.stdout
        if clear_screen:
            target.write("\033[2J\033[H")
        target.write(self.render(history_limit=history_limit) + "\n")
        target.flush()
