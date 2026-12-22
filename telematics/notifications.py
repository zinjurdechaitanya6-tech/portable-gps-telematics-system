"""Local simulated alert notification formatter and deduplicating dispatcher."""

from dataclasses import dataclass
from datetime import datetime

from telematics.monitoring import AlertEvent, AlertType


_ALERT_TITLES: dict[AlertType, str] = {
    AlertType.OVERSPEED: "Overspeed Alert",
    AlertType.STALE_TELEMETRY: "Telemetry Timeout Alert",
    AlertType.MOVEMENT_WHILE_LOCKED: "Unauthorized Movement Alert (Simulated Lock)",
    AlertType.GEOFENCE_EXIT: "Geofence Exit Alert",
}


def format_alert_notification(alert: AlertEvent) -> tuple[str, str]:
    """Format an AlertEvent into a (subject, body) pair for local simulated delivery."""
    title = _ALERT_TITLES.get(alert.alert_type, alert.alert_type.value)
    subject = f"[{alert.vehicle_id}] {title}"
    ts_str = alert.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
    body = f"{subject} at {ts_str}: {alert.message}"
    return subject, body


@dataclass(frozen=True)
class NotificationRecord:
    """Recorded result of a local simulated alert notification."""

    vehicle_id: str
    alert_type: AlertType
    channel: str
    status: str
    subject: str
    message: str
    timestamp: datetime


class SimulatedNotifier:
    """Deduplicating local notification simulator (no external delivery)."""

    def __init__(self, channel: str = "local_sim") -> None:
        self.channel = channel
        self._active_keys: set[tuple[str, AlertType]] = set()
        self._history: list[NotificationRecord] = []

    @property
    def history(self) -> list[NotificationRecord]:
        """Return a copy of all recorded simulated notifications."""
        return list(self._history)

    def process_alerts(
        self,
        alerts_by_vehicle: dict[str, list[AlertEvent]],
    ) -> list[NotificationRecord]:
        """Emit notifications for newly active alerts, deduplicating ongoing ones."""
        current_keys: set[tuple[str, AlertType]] = set()
        newly_delivered: list[NotificationRecord] = []

        for vid in sorted(alerts_by_vehicle):
            for alert in alerts_by_vehicle[vid]:
                key = (vid, alert.alert_type)
                current_keys.add(key)
                if key not in self._active_keys:
                    subject, body = format_alert_notification(alert)
                    record = NotificationRecord(
                        vehicle_id=vid,
                        alert_type=alert.alert_type,
                        channel=self.channel,
                        status="SIMULATED_DELIVERED",
                        subject=subject,
                        message=body,
                        timestamp=alert.timestamp,
                    )
                    self._history.append(record)
                    newly_delivered.append(record)

        self._active_keys = current_keys
        return newly_delivered
