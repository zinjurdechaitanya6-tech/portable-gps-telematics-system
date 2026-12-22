"""Vehicle telematics demonstration package."""

from telematics.acceptance import (
    AcceptanceCheckResult,
    AcceptanceReport,
    AcceptanceThresholds,
    SampleErrorMetrics,
    evaluate_synchronized_samples,
    render_acceptance_report_markdown,
    run_local_acceptance_suite,
)
from telematics.adapters import (
    CSVTelemetryAdapter,
    InfluxDBTelemetryAdapter,
    InMemoryTelemetryAdapter,
    StorageAdapterError,
    TelemetryStorageAdapter,
)
from telematics.analytics import RouteAnalytics, compute_route_analytics, query_and_analyze_route
from telematics.display import LocalTelemetryDisplay
from telematics.engine_control import InvalidStateTransitionError, SimulatedEngineController
from telematics.models import EngineState, GPSRecord, TelemetrySnapshot
from telematics.monitoring import (
    AlertConfig,
    AlertEvent,
    AlertType,
    GeofenceConfig,
    VehicleMonitor,
    haversine_distance_m,
    ingest_telemetry_json,
)
from telematics.nmea import (
    NMEAChecksumError,
    NMEAError,
    NMEAMissingFixError,
    NMEAParseError,
    compute_nmea_checksum,
    load_nmea_file,
    parse_rmc_to_telemetry,
    verify_nmea_checksum,
)
from telematics.notifications import NotificationRecord, SimulatedNotifier, format_alert_notification
from telematics.simulator import GPSSimulator
from telematics.storage import CSVTelemetryWriter, TelemetryReadError, TelemetryWriteError, read_telemetry_csv
from telematics.validator import ValidationError, parse_and_validate_gps
from telematics.visualizer import generate_route_html, group_snapshots_by_vehicle, visualize_csv_to_html

__all__ = [
    "AcceptanceCheckResult",
    "AcceptanceReport",
    "AcceptanceThresholds",
    "AlertConfig",
    "AlertEvent",
    "AlertType",
    "CSVTelemetryAdapter",
    "CSVTelemetryWriter",
    "EngineState",
    "GPSRecord",
    "GPSSimulator",
    "GeofenceConfig",
    "InMemoryTelemetryAdapter",
    "InfluxDBTelemetryAdapter",
    "InvalidStateTransitionError",
    "LocalTelemetryDisplay",
    "NMEAChecksumError",
    "NMEAError",
    "NMEAMissingFixError",
    "NMEAParseError",
    "NotificationRecord",
    "RouteAnalytics",
    "SampleErrorMetrics",
    "SimulatedEngineController",
    "SimulatedNotifier",
    "StorageAdapterError",
    "TelemetryReadError",
    "TelemetrySnapshot",
    "TelemetryStorageAdapter",
    "TelemetryWriteError",
    "ValidationError",
    "VehicleMonitor",
    "compute_nmea_checksum",
    "compute_route_analytics",
    "evaluate_synchronized_samples",
    "format_alert_notification",
    "generate_route_html",
    "group_snapshots_by_vehicle",
    "haversine_distance_m",
    "ingest_telemetry_json",
    "load_nmea_file",
    "parse_and_validate_gps",
    "parse_rmc_to_telemetry",
    "query_and_analyze_route",
    "read_telemetry_csv",
    "render_acceptance_report_markdown",
    "run_local_acceptance_suite",
    "verify_nmea_checksum",
    "visualize_csv_to_html",
]
