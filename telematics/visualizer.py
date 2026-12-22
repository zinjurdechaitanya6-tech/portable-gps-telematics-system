"""Offline standalone HTML + embedded SVG route visualization for recorded telemetry."""

import html
import json
from pathlib import Path
from typing import Optional, Union

from telematics.models import EngineState, TelemetrySnapshot
from telematics.monitoring import AlertConfig, AlertEvent, VehicleMonitor, haversine_distance_m
from telematics.storage import TelemetryWriteError, read_telemetry_csv


def group_snapshots_by_vehicle(
    snapshots: list[TelemetrySnapshot],
) -> dict[str, list[TelemetrySnapshot]]:
    """Group telemetry snapshots by vehicle_id while preserving chronological order per vehicle."""
    grouped: dict[str, list[TelemetrySnapshot]] = {}
    for snap in snapshots:
        vid = snap.record.vehicle_id
        grouped.setdefault(vid, []).append(snap)
    return {vid: grouped[vid] for vid in sorted(grouped)}


def _project_points(
    snapshots: list[TelemetrySnapshot],
    width: int = 800,
    height: int = 440,
    padding: int = 56,
) -> tuple[list[tuple[float, float]], tuple[float, float, float, float]]:
    """Project (longitude, latitude) pairs into SVG (x, y) coordinates."""
    lats = [s.record.latitude for s in snapshots]
    lons = [s.record.longitude for s in snapshots]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    span_lon = max_lon - min_lon
    span_lat = max_lat - min_lat
    plot_w = width - 2 * padding
    plot_h = height - 2 * padding

    coords: list[tuple[float, float]] = []
    for snap in snapshots:
        if span_lon == 0.0:
            x = width / 2.0
        else:
            x = padding + ((snap.record.longitude - min_lon) / span_lon) * plot_w

        if span_lat == 0.0:
            y = height / 2.0
        else:
            # Higher latitude maps toward top of SVG (smaller y)
            y = height - padding - ((snap.record.latitude - min_lat) / span_lat) * plot_h

        coords.append((round(x, 2), round(y, 2)))

    return coords, (min_lat, max_lat, min_lon, max_lon)


def _build_vehicle_payload(
    vehicle_id: str,
    snapshots: list[TelemetrySnapshot],
    alerts: list[AlertEvent],
    overspeed_kmh: float = 80.0,
    svg_w: int = 800,
    svg_h: int = 440,
    pad: int = 56,
) -> dict[str, object]:
    """Build projection, summary, alert, and playback payload for a single vehicle."""
    coords, (min_lat, max_lat, min_lon, max_lon) = _project_points(
        snapshots, width=svg_w, height=svg_h, padding=pad
    )
    points: list[dict[str, object]] = []
    cum_distance_m = 0.0
    for idx, (snap, (x, y)) in enumerate(zip(snapshots, coords), start=1):
        rec = snap.record
        if idx > 1:
            prev_rec = snapshots[idx - 2].record
            cum_distance_m += haversine_distance_m(
                prev_rec.latitude,
                prev_rec.longitude,
                rec.latitude,
                rec.longitude,
            )
        ts_str = rec.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        dist_str = f"{cum_distance_m:.1f} m" if cum_distance_m < 1000.0 else f"{cum_distance_m / 1000.0:.2f} km"
        points.append(
            {
                "index": idx,
                "vehicleId": rec.vehicle_id,
                "x": x,
                "y": y,
                "timestamp": ts_str,
                "latitude": f"{rec.latitude:.6f}",
                "longitude": f"{rec.longitude:.6f}",
                "latNum": round(rec.latitude, 6),
                "lonNum": round(rec.longitude, 6),
                "speedNum": f"{rec.speed_kmh:.2f}",
                "speedVal": round(rec.speed_kmh, 2),
                "speed": f"{rec.speed_kmh:.2f} km/h",
                "distanceM": round(cum_distance_m, 1),
                "distanceText": dist_str,
                "engineState": snap.engine_state.value,
            }
        )

    speeds = [s.record.speed_kmh for s in snapshots]
    locked_count = sum(1 for s in snapshots if s.engine_state == EngineState.LOCKED)
    unlocked_count = len(snapshots) - locked_count
    latest_pt = points[-1]
    alert_eval_time = latest_pt["timestamp"]

    return {
        "vehicleId": vehicle_id,
        "boundsText": f"Lat range: {min_lat:.6f} to {max_lat:.6f} | Lon range: {min_lon:.6f} to {max_lon:.6f}",
        "polylinePoints": " ".join(f"{x},{y}" for x, y in coords),
        "startX": coords[0][0],
        "startY": coords[0][1],
        "endX": coords[-1][0],
        "endY": coords[-1][1],
        "routePoints": len(snapshots),
        "maxSpeed": f"{max(speeds):.2f} km/h",
        "overspeedLimit": overspeed_kmh,
        "engineStatesSummary": f"{unlocked_count} UNLOCKED / {locked_count} LOCKED",
        "startTime": points[0]["timestamp"],
        "endTime": points[-1]["timestamp"],
        "latestTimestamp": latest_pt["timestamp"],
        "latestCoords": f"{latest_pt['latitude']}, {latest_pt['longitude']}",
        "latestSpeed": latest_pt["speed"],
        "latestEngineState": latest_pt["engineState"],
        "alertEvalTime": alert_eval_time,
        "alerts": [
            {"type": a.alert_type.value, "message": a.message}
            for a in alerts
        ],
        "points": points,
    }


def _evaluate_fleet_alerts(
    grouped: dict[str, list[TelemetrySnapshot]],
    monitor: Optional[VehicleMonitor] = None,
    alert_config: Optional[AlertConfig] = None,
) -> tuple[dict[str, list[AlertEvent]], float]:
    """Return per-vehicle active alerts from an existing monitor or a fresh VehicleMonitor."""
    if monitor is not None:
        alerts_by_vehicle: dict[str, list[AlertEvent]] = {}
        for vid, veh_snaps in grouped.items():
            last_ts = veh_snaps[-1].record.timestamp
            alerts_by_vehicle[vid] = monitor.alerts_for(vid, now=last_ts)
        return alerts_by_vehicle, monitor.config.overspeed_kmh

    local_monitor = VehicleMonitor(config=alert_config)
    for vid, veh_snaps in grouped.items():
        for snap in veh_snaps:
            local_monitor.ingest(
                {
                    "vehicle_id": snap.record.vehicle_id,
                    "timestamp": snap.record.timestamp.isoformat(),
                    "latitude": snap.record.latitude,
                    "longitude": snap.record.longitude,
                    "speed_kmh": snap.record.speed_kmh,
                    "ignition_state": snap.engine_state.value,
                },
                now=snap.record.timestamp,
            )
    return {vid: local_monitor.alerts_for(vid, now=grouped[vid][-1].record.timestamp) for vid in grouped}, local_monitor.config.overspeed_kmh


def generate_route_html(
    snapshots: list[TelemetrySnapshot],
    monitor: Optional[VehicleMonitor] = None,
    alert_config: Optional[AlertConfig] = None,
) -> str:
    """Build a standalone offline HTML dashboard with fleet selection, speed gauge, alert banner, and playback."""
    if not snapshots:
        raise ValueError("Cannot generate route visualization from empty snapshot list.")

    svg_w, svg_h, pad = 800, 440, 56
    grouped = group_snapshots_by_vehicle(snapshots)
    vehicle_ids = list(grouped.keys())
    alerts_by_vehicle, overspeed_limit = _evaluate_fleet_alerts(
        grouped, monitor=monitor, alert_config=alert_config
    )

    fleet_payload: dict[str, dict[str, object]] = {
        vid: _build_vehicle_payload(
            vid,
            grouped[vid],
            alerts=alerts_by_vehicle.get(vid, []),
            overspeed_kmh=overspeed_limit,
            svg_w=svg_w,
            svg_h=svg_h,
            pad=pad,
        )
        for vid in vehicle_ids
    }

    initial_vid = vehicle_ids[0]
    initial_data = fleet_payload[initial_vid]
    initial_points: list[dict[str, object]] = initial_data["points"]  # type: ignore[assignment]

    point_elements: list[str] = []
    table_rows: list[str] = []
    for idx, pt in enumerate(initial_points, start=1):
        state_val = str(pt["engineState"])
        color = "#dc2626" if state_val == "LOCKED" else "#16a34a"
        tooltip = html.escape(
            f"#{idx} | {pt['timestamp']} | ({pt['latitude']}, {pt['longitude']}) | "
            f"{pt['speed']} | {state_val}"
        )
        point_elements.append(
            f'<circle cx="{pt["x"]}" cy="{pt["y"]}" r="5.5" fill="{color}" stroke="#ffffff" stroke-width="1.5">'
            f"<title>{tooltip}</title></circle>"
        )
        badge_cls = "badge-locked" if state_val == "LOCKED" else "badge-unlocked"
        table_rows.append(
            f'<tr data-step-index="{idx - 1}">'
            f"<td>{idx}</td>"
            f"<td>{html.escape(str(pt['vehicleId']))}</td>"
            f"<td>{html.escape(str(pt['timestamp']))}</td>"
            f"<td>{pt['latitude']}</td>"
            f"<td>{pt['longitude']}</td>"
            f"<td>{pt['speedNum']}</td>"
            f'<td><span class="badge {badge_cls}">{html.escape(state_val)}</span></td>'
            "</tr>"
        )

    vehicle_options = "\n".join(
        f'<option value="{html.escape(vid)}"{" selected" if vid == initial_vid else ""}>'
        f"{html.escape(vid)} ({len(grouped[vid])} pts)</option>"
        for vid in vehicle_ids
    )

    fleet_json = json.dumps(fleet_payload).replace("</", "<\\/")
    vehicle_order_json = json.dumps(vehicle_ids).replace("</", "<\\/")
    max_slider_idx = len(initial_points) - 1
    first_pt = initial_points[0]
    first_badge_cls = "badge-locked" if first_pt["engineState"] == "LOCKED" else "badge-unlocked"
    first_marker_color = "#dc2626" if first_pt["engineState"] == "LOCKED" else "#16a34a"
    title_label = html.escape(", ".join(vehicle_ids))

    initial_alerts: list[dict[str, str]] = initial_data["alerts"]  # type: ignore[assignment]
    eval_time_str = html.escape(str(initial_data["alertEvalTime"]))
    if initial_alerts:
        alert_banner_cls = "alert-banner alert-active"
        alert_banner_html = (
            " | ".join(f"[{html.escape(a['type'])}] {html.escape(a['message'])}" for a in initial_alerts)
            + f" (evaluated at {eval_time_str})"
        )
    else:
        alert_banner_cls = "alert-banner alert-clear"
        alert_banner_html = f"No active alerts for {html.escape(initial_vid)} (evaluated at {eval_time_str})."

    first_speed_val = float(first_pt["speedVal"])  # type: ignore[arg-type]
    gauge_pct = min(100.0, max(0.0, (first_speed_val / 120.0) * 100.0))
    gauge_color = "#dc2626" if first_speed_val > overspeed_limit else "#2563eb"

    fleet_overview_rows: list[str] = []
    for vid in vehicle_ids:
        vdata = fleet_payload[vid]
        valerts: list[dict[str, str]] = vdata["alerts"]  # type: ignore[assignment]
        v_badge = "badge-locked" if vdata["latestEngineState"] == "LOCKED" else "badge-unlocked"
        alert_text = ", ".join(a["type"] for a in valerts) if valerts else "Clear"
        fleet_overview_rows.append(
            "<tr>"
            f"<td>{html.escape(vid)}</td>"
            f"<td>{html.escape(str(vdata['latestTimestamp']))}</td>"
            f"<td>{html.escape(str(vdata['latestCoords']))}</td>"
            f"<td>{html.escape(str(vdata['latestSpeed']))}</td>"
            f'<td><span class="badge {v_badge}">{html.escape(str(vdata["latestEngineState"]))} (Simulated)</span></td>'
            f"<td>{html.escape(alert_text)}</td>"
            "</tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Offline Vehicle Route Report — {title_label}</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; color: #0f172a; background: #f8fafc; }}
    .container {{ max-width: 960px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 24px; }}
    h1 {{ margin: 0 0 6px 0; font-size: 22px; }}
    .subtitle {{ color: #475569; margin: 0 0 16px 0; font-size: 14px; }}
    .fleet-bar {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 16px; padding: 10px 12px; background: #f1f5f9; border-radius: 8px; }}
    .fleet-bar label {{ font-size: 13px; font-weight: 600; color: #334155; }}
    .fleet-bar select {{ padding: 6px 10px; border-radius: 6px; border: 1px solid #cbd5e1; font-size: 13px; background: #ffffff; min-width: 180px; }}
    .fleet-count {{ font-size: 12px; color: #475569; margin-left: auto; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 20px; }}
    .card {{ background: #f1f5f9; border-radius: 8px; padding: 12px; }}
    .card-label {{ font-size: 12px; color: #475569; text-transform: uppercase; letter-spacing: 0.04em; }}
    .card-value {{ font-size: 16px; font-weight: 600; margin-top: 4px; }}
    .svg-wrap {{ border: 1px solid #cbd5e1; border-radius: 8px; background: #ffffff; overflow: hidden; margin-bottom: 20px; }}
    #geo-map {{ width: 100%; height: 400px; border: 1px solid #cbd5e1; border-radius: 8px; margin-bottom: 16px; }}
    .legend {{ display: flex; gap: 18px; font-size: 13px; color: #334155; margin: 8px 0 18px 0; flex-wrap: wrap; }}
    .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #e2e8f0; }}
    th {{ background: #f8fafc; color: #334155; font-weight: 600; }}
    .badge {{ padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }}
    .badge-unlocked {{ background: #dcfce7; color: #166534; }}
    .badge-locked {{ background: #fee2e2; color: #991b1b; }}
    .playback-panel {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 14px; margin-bottom: 18px; }}
    .playback-controls {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }}
    .playback-controls button {{ background: #2563eb; color: #ffffff; border: none; border-radius: 6px; padding: 6px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }}
    .playback-controls button.secondary {{ background: #475569; }}
    .playback-controls button:disabled {{ background: #94a3b8; cursor: not-allowed; }}
    .playback-controls select {{ padding: 5px 8px; border-radius: 6px; border: 1px solid #cbd5e1; font-size: 13px; background: #ffffff; }}
    .playback-controls input[type="range"] {{ flex: 1; min-width: 180px; cursor: pointer; }}
    .playback-readout {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; font-size: 13px; }}
    .readout-item {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; }}
    .readout-label {{ font-size: 11px; color: #64748b; text-transform: uppercase; }}
    .readout-value {{ font-weight: 600; margin-top: 2px; }}
    .table-wrap {{ overflow-x: auto; }}
    .alert-banner {{ padding: 10px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; margin-bottom: 16px; border: 1px solid transparent; }}
    .alert-clear {{ background: #f0fdf4; color: #166534; border-color: #bbf7d0; }}
    .alert-active {{ background: #fef2f2; color: #991b1b; border-color: #fecaca; }}
    .gauge-panel {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 12px 14px; margin-bottom: 18px; }}
    .gauge-header {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px; font-size: 13px; }}
    .gauge-track {{ width: 100%; height: 14px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }}
    .gauge-fill {{ height: 100%; transition: width 0.2s ease, background-color 0.2s ease; }}
    .gauge-scale {{ display: flex; justify-content: space-between; font-size: 11px; color: #64748b; margin-top: 4px; }}
    .section-title {{ font-size: 15px; font-weight: 700; margin: 18px 0 8px 0; color: #1e293b; }}
    tr.active-row {{ background: #eff6ff; }}
    @media (max-width: 600px) {{
      body {{ margin: 10px; }}
      .container {{ padding: 14px; }}
      .cards, .playback-readout {{ grid-template-columns: 1fr; }}
      .playback-controls input[type="range"] {{ flex: 1 1 100%; min-width: 0; }}
      .fleet-count {{ margin-left: 0; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <h1>Offline Vehicle Route &amp; Playback Dashboard</h1>
    <p class="subtitle">Offline Playback of Recorded/Simulated Telemetry (Not Live Tracking; No Physical Hardware)</p>

    <div class="fleet-bar" id="fleet-bar">
      <label for="vehicle-select">Vehicle:</label>
      <select id="vehicle-select" aria-label="Select vehicle">
        {vehicle_options}
      </select>
      <span class="fleet-count" id="fleet-count">{len(vehicle_ids)} vehicle(s) in recording</span>
    </div>

    <div class="{alert_banner_cls}" id="alert-banner" role="status">{alert_banner_html}</div>

    <div class="gauge-panel" id="speed-gauge" aria-label="Speed gauge">
      <div class="gauge-header">
        <span style="font-weight:600;color:#334155;">Playback Speed Gauge (Offline Simulated)</span>
        <span id="gauge-speed-value" style="font-weight:700;color:{gauge_color};">{first_pt["speed"]}</span>
      </div>
      <div class="gauge-track">
        <div id="gauge-fill" class="gauge-fill" style="width:{gauge_pct:.1f}%;background-color:{gauge_color};"></div>
      </div>
      <div class="gauge-scale">
        <span>0 km/h</span>
        <span>Overspeed limit: {overspeed_limit:.0f} km/h</span>
        <span>120+ km/h</span>
      </div>
    </div>

    <div class="cards">
      <div class="card"><div class="card-label">Vehicle ID</div><div class="card-value" id="card-vehicle-id">{html.escape(initial_vid)}</div></div>
      <div class="card"><div class="card-label">Route Points</div><div class="card-value" id="card-route-points">{initial_data["routePoints"]}</div></div>
      <div class="card"><div class="card-label">Max Speed</div><div class="card-value" id="card-max-speed">{initial_data["maxSpeed"]}</div></div>
      <div class="card"><div class="card-label">Engine States</div><div class="card-value" id="card-engine-states">{initial_data["engineStatesSummary"]}</div></div>
      <div class="card"><div class="card-label">Start Time</div><div class="card-value" id="card-start-time">{html.escape(str(initial_data["startTime"]))}</div></div>
      <div class="card"><div class="card-label">End Time</div><div class="card-value" id="card-end-time">{html.escape(str(initial_data["endTime"]))}</div></div>
    </div>

    <div id="geo-map" aria-label="Geographic route map"></div>
    <div id="map-source-note" style="font-size:12px;color:#475569;margin:-10px 0 14px 0;">
      Map source: OpenStreetMap (Leaflet) | Displaying raw recorded GPS readings (no map-snapping applied). Offline SVG fallback activates automatically if map tiles are unavailable.
    </div>

    <div class="svg-wrap" id="svg-fallback">
      <svg viewBox="0 0 {svg_w} {svg_h}" width="100%" height="auto" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Simulated vehicle route SVG">
        <rect x="0" y="0" width="{svg_w}" height="{svg_h}" fill="#f8fafc" />
        <rect x="{pad}" y="{pad}" width="{svg_w - 2 * pad}" height="{svg_h - 2 * pad}" fill="#ffffff" stroke="#cbd5e1" stroke-width="1" />
        <text id="svg-bounds-label" x="{pad}" y="28" font-size="12" fill="#475569">{html.escape(str(initial_data["boundsText"]))}</text>
        <polyline id="route-polyline" fill="none" stroke="#2563eb" stroke-width="2.5" points="{initial_data["polylinePoints"]}" />
        <g id="route-points-layer">{"".join(point_elements)}</g>
        <circle id="start-marker-circle" cx="{initial_data["startX"]}" cy="{initial_data["startY"]}" r="9" fill="none" stroke="#0f172a" stroke-width="2" />
        <text id="start-marker-label" x="{float(initial_data["startX"]) + 12}" y="{float(initial_data["startY"]) - 8}" font-size="12" font-weight="700" fill="#0f172a">START</text>
        <circle id="end-marker-circle" cx="{initial_data["endX"]}" cy="{initial_data["endY"]}" r="9" fill="none" stroke="#7c3aed" stroke-width="2" stroke-dasharray="3,2" />
        <text id="end-marker-label" x="{float(initial_data["endX"]) + 12}" y="{float(initial_data["endY"]) + 14}" font-size="12" font-weight="700" fill="#7c3aed">END</text>
        <circle id="vehicle-marker" cx="{initial_data["startX"]}" cy="{initial_data["startY"]}" r="8" fill="{first_marker_color}" stroke="#1d4ed8" stroke-width="3" />
      </svg>
    </div>

    <div class="playback-panel" aria-label="Interactive route playback">
      <div class="playback-controls">
        <button id="btn-play" type="button">Play</button>
        <button id="btn-pause" type="button" class="secondary">Pause</button>
        <button id="btn-reset" type="button" class="secondary">Reset</button>
        <label for="speed-select" style="font-size:13px;color:#334155;">Speed:</label>
        <select id="speed-select" aria-label="Playback speed">
          <option value="0.5">0.5×</option>
          <option value="1" selected>1×</option>
          <option value="2">2×</option>
        </select>
        <input id="timeline-slider" type="range" min="0" max="{max_slider_idx}" value="0" aria-label="Timeline slider" />
        <span id="step-counter" style="font-size:13px;font-weight:600;color:#334155;">1 / {len(initial_points)}</span>
      </div>
      <div class="playback-readout">
        <div class="readout-item"><div class="readout-label">Selected Timestamp</div><div class="readout-value" id="pb-timestamp">{html.escape(str(first_pt["timestamp"]))}</div></div>
        <div class="readout-item"><div class="readout-label">Coordinates</div><div class="readout-value" id="pb-coords">{first_pt["latitude"]}, {first_pt["longitude"]}</div></div>
        <div class="readout-item"><div class="readout-label">Speed</div><div class="readout-value" id="pb-speed">{first_pt["speed"]}</div></div>
        <div class="readout-item"><div class="readout-label">Traveled Distance</div><div class="readout-value" id="pb-distance">{first_pt["distanceText"]}</div></div>
        <div class="readout-item"><div class="readout-label">Simulated Engine State</div><div class="readout-value"><span id="pb-engine" class="badge {first_badge_cls}">{html.escape(str(first_pt["engineState"]))}</span></div></div>
      </div>
    </div>

    <div class="legend">
      <span><span class="dot" style="background:#16a34a;"></span>UNLOCKED point</span>
      <span><span class="dot" style="background:#dc2626;"></span>LOCKED point (simulated)</span>
      <span><span class="dot" style="border:2px solid #0f172a;background:transparent;"></span>START marker</span>
      <span><span class="dot" style="border:2px dashed #7c3aed;background:transparent;"></span>END marker</span>
    </div>

    <div class="section-title">Latest Telemetry &amp; Simulated Lock Status Per Vehicle</div>
    <div class="table-wrap" style="margin-bottom: 18px;">
      <table id="fleet-latest-table">
        <thead>
          <tr>
            <th>Vehicle ID</th>
            <th>Latest Timestamp (UTC)</th>
            <th>Latest Coordinates</th>
            <th>Latest Speed</th>
            <th>Simulated Lock Status</th>
            <th>Active Alerts</th>
          </tr>
        </thead>
        <tbody>
          {"".join(fleet_overview_rows)}
        </tbody>
      </table>
    </div>

    <div class="section-title">Selected Vehicle Route History</div>
    <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>#</th>
          <th>Vehicle ID</th>
          <th>Timestamp (UTC)</th>
          <th>Latitude</th>
          <th>Longitude</th>
          <th>Speed (km/h)</th>
          <th>Engine State (Simulated)</th>
        </tr>
      </thead>
      <tbody id="telemetry-tbody">
        {"".join(table_rows)}
      </tbody>
    </table>
    </div>
  </div>
  <script>
    (function () {{
      const FLEET_DATA = {fleet_json};
      const VEHICLE_ORDER = {vehicle_order_json};

      const vehicleSelect = document.getElementById("vehicle-select");
      const cardVehicleId = document.getElementById("card-vehicle-id");
      const cardRoutePoints = document.getElementById("card-route-points");
      const cardMaxSpeed = document.getElementById("card-max-speed");
      const cardEngineStates = document.getElementById("card-engine-states");
      const cardStartTime = document.getElementById("card-start-time");
      const cardEndTime = document.getElementById("card-end-time");

      const svgBoundsLabel = document.getElementById("svg-bounds-label");
      const routePolyline = document.getElementById("route-polyline");
      const routePointsLayer = document.getElementById("route-points-layer");
      const startMarkerCircle = document.getElementById("start-marker-circle");
      const startMarkerLabel = document.getElementById("start-marker-label");
      const endMarkerCircle = document.getElementById("end-marker-circle");
      const endMarkerLabel = document.getElementById("end-marker-label");
      const telemetryTbody = document.getElementById("telemetry-tbody");

      const marker = document.getElementById("vehicle-marker");
      const btnPlay = document.getElementById("btn-play");
      const btnPause = document.getElementById("btn-pause");
      const btnReset = document.getElementById("btn-reset");
      const speedSelect = document.getElementById("speed-select");
      const slider = document.getElementById("timeline-slider");
      const stepCounter = document.getElementById("step-counter");
      const pbTimestamp = document.getElementById("pb-timestamp");
      const pbCoords = document.getElementById("pb-coords");
      const pbSpeed = document.getElementById("pb-speed");
      const pbDistance = document.getElementById("pb-distance");
      const pbEngine = document.getElementById("pb-engine");
      const alertBanner = document.getElementById("alert-banner");
      const gaugeSpeedValue = document.getElementById("gauge-speed-value");
      const gaugeFill = document.getElementById("gauge-fill");
      const geoMapEl = document.getElementById("geo-map");
      const svgFallbackEl = document.getElementById("svg-fallback");

      let geoMap = null;
      let geoPolyline = null;
      let geoMarker = null;
      let geoStartMarker = null;
      let geoEndMarker = null;

      if (typeof L !== "undefined" && geoMapEl) {{
        geoMap = L.map("geo-map").setView([19.8762, 75.3433], 14);
        L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
          maxZoom: 19,
          attribution: "&copy; OpenStreetMap contributors"
        }}).addTo(geoMap);
        geoPolyline = L.polyline([], {{ color: "#2563eb", weight: 3.5 }}).addTo(geoMap);
        geoStartMarker = L.circleMarker([19.8762, 75.3433], {{
          radius: 7, color: "#0f172a", weight: 2.5, fillColor: "#ffffff", fillOpacity: 1
        }}).bindTooltip("START", {{ permanent: false }}).addTo(geoMap);
        geoEndMarker = L.circleMarker([19.8762, 75.3433], {{
          radius: 7, color: "#7c3aed", weight: 2.5, fillColor: "#ffffff", fillOpacity: 1
        }}).bindTooltip("DESTINATION", {{ permanent: false }}).addTo(geoMap);
        geoMarker = L.circleMarker([19.8762, 75.3433], {{
          radius: 8, color: "#1d4ed8", weight: 3, fillColor: "#16a34a", fillOpacity: 1
        }}).addTo(geoMap);
        if (svgFallbackEl) svgFallbackEl.style.display = "none";
      }} else if (geoMapEl) {{
        geoMapEl.style.display = "none";
      }}

      let activePoints = [];
      let activeOverspeedLimit = 80.0;
      let rows = [];
      let currentIndex = 0;
      let timerId = null;

      function stopPlayback() {{
        if (timerId !== null) {{
          clearInterval(timerId);
          timerId = null;
        }}
      }}

      function selectPoint(index) {{
        if (!activePoints.length) return;
        const clamped = Math.max(0, Math.min(activePoints.length - 1, index));
        currentIndex = clamped;
        const pt = activePoints[clamped];

        marker.setAttribute("cx", String(pt.x));
        marker.setAttribute("cy", String(pt.y));
        marker.setAttribute("fill", pt.engineState === "LOCKED" ? "#dc2626" : "#16a34a");

        slider.value = String(clamped);
        stepCounter.textContent = pt.index + " / " + activePoints.length;
        pbTimestamp.textContent = pt.timestamp;
        pbCoords.textContent = pt.latitude + ", " + pt.longitude;
        pbSpeed.textContent = pt.speed;
        if (pbDistance) pbDistance.textContent = pt.distanceText || "0.0 m";
        pbEngine.textContent = pt.engineState;
        pbEngine.className = "badge " + (pt.engineState === "LOCKED" ? "badge-locked" : "badge-unlocked");

        if (geoMap && geoMarker && pt.latNum !== undefined && pt.lonNum !== undefined) {{
          geoMarker.setLatLng([pt.latNum, pt.lonNum]);
          geoMarker.setStyle({{ fillColor: pt.engineState === "LOCKED" ? "#dc2626" : "#16a34a" }});
          geoMarker.bindPopup("<b>" + pt.vehicleId + "</b><br>" + pt.timestamp + "<br>" + pt.speed + " | " + (pt.distanceText || "0.0 m"));
        }}

        if (gaugeSpeedValue && gaugeFill) {{
          const spd = Number(pt.speedVal) || 0;
          const pct = Math.min(100, Math.max(0, (spd / 120) * 100));
          const gColor = spd > activeOverspeedLimit ? "#dc2626" : "#2563eb";
          gaugeSpeedValue.textContent = pt.speed;
          gaugeSpeedValue.style.color = gColor;
          gaugeFill.style.width = pct.toFixed(1) + "%";
          gaugeFill.style.backgroundColor = gColor;
        }}

        rows.forEach((row, idx) => {{
          row.classList.toggle("active-row", idx === clamped);
        }});
      }}

      function renderVehicleScene(data) {{
        cardVehicleId.textContent = data.vehicleId;
        cardRoutePoints.textContent = String(data.routePoints);
        cardMaxSpeed.textContent = data.maxSpeed;
        cardEngineStates.textContent = data.engineStatesSummary;
        cardStartTime.textContent = data.startTime;
        cardEndTime.textContent = data.endTime;

        svgBoundsLabel.textContent = data.boundsText;
        routePolyline.setAttribute("points", data.polylinePoints);

        startMarkerCircle.setAttribute("cx", String(data.startX));
        startMarkerCircle.setAttribute("cy", String(data.startY));
        startMarkerLabel.setAttribute("x", String(Number(data.startX) + 12));
        startMarkerLabel.setAttribute("y", String(Number(data.startY) - 8));

        endMarkerCircle.setAttribute("cx", String(data.endX));
        endMarkerCircle.setAttribute("cy", String(data.endY));
        endMarkerLabel.setAttribute("x", String(Number(data.endX) + 12));
        endMarkerLabel.setAttribute("y", String(Number(data.endY) + 14));

        if (typeof document.createElementNS === "function") {{
          routePointsLayer.innerHTML = "";
          data.points.forEach((pt) => {{
            const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
            c.setAttribute("cx", String(pt.x));
            c.setAttribute("cy", String(pt.y));
            c.setAttribute("r", "5.5");
            c.setAttribute("fill", pt.engineState === "LOCKED" ? "#dc2626" : "#16a34a");
            c.setAttribute("stroke", "#ffffff");
            c.setAttribute("stroke-width", "1.5");
            const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
            title.textContent = "#" + pt.index + " | " + pt.timestamp + " | (" + pt.latitude + ", " + pt.longitude + ") | " + pt.speed + " | " + pt.engineState;
            c.appendChild(title);
            routePointsLayer.appendChild(c);
          }});
        }}

        if (typeof document.createElement === "function") {{
          telemetryTbody.innerHTML = "";
          rows = data.points.map((pt, idx) => {{
            const tr = document.createElement("tr");
            tr.setAttribute("data-step-index", String(idx));
            const vals = [String(pt.index), pt.vehicleId, pt.timestamp, pt.latitude, pt.longitude, pt.speedNum];
            vals.forEach((val) => {{
              const td = document.createElement("td");
              td.textContent = val;
              tr.appendChild(td);
            }});
            const stateTd = document.createElement("td");
            const badge = document.createElement("span");
            badge.className = "badge " + (pt.engineState === "LOCKED" ? "badge-locked" : "badge-unlocked");
            badge.textContent = pt.engineState;
            stateTd.appendChild(badge);
            tr.appendChild(stateTd);
            telemetryTbody.appendChild(tr);
            return tr;
          }});
        }} else {{
          rows = Array.from(document.querySelectorAll("tbody tr[data-step-index]"));
        }}
      }}

      function selectVehicle(vehicleId) {{
        stopPlayback();
        const data = FLEET_DATA[vehicleId] || FLEET_DATA[VEHICLE_ORDER[0]];
        if (!data) return;
        vehicleSelect.value = data.vehicleId;
        activePoints = data.points || [];
        activeOverspeedLimit = Number(data.overspeedLimit) || 80.0;

        if (alertBanner) {{
          const alerts = data.alerts || [];
          const evalAt = data.alertEvalTime || "";
          if (alerts.length > 0) {{
            alertBanner.className = "alert-banner alert-active";
            alertBanner.textContent = alerts.map((a) => "[" + a.type + "] " + a.message).join(" | ") + " (evaluated at " + evalAt + ")";
          }} else {{
            alertBanner.className = "alert-banner alert-clear";
            alertBanner.textContent = "No active alerts for " + data.vehicleId + " (evaluated at " + evalAt + ").";
          }}
        }}

        renderVehicleScene(data);
        if (geoMap && geoPolyline && activePoints.length) {{
          const latlngs = activePoints.map((p) => [p.latNum, p.lonNum]);
          geoPolyline.setLatLngs(latlngs);
          geoStartMarker.setLatLng(latlngs[0]);
          geoEndMarker.setLatLng(latlngs[latlngs.length - 1]);
          if (latlngs.length > 1) {{
            geoMap.fitBounds(geoPolyline.getBounds(), {{ padding: [30, 30] }});
          }} else {{
            geoMap.setView(latlngs[0], 15);
          }}
        }}
        slider.min = "0";
        slider.max = String(Math.max(0, activePoints.length - 1));
        slider.disabled = activePoints.length <= 1;
        selectPoint(0);
      }}

      function startPlayback() {{
        stopPlayback();
        if (activePoints.length <= 1) {{
          selectPoint(0);
          return;
        }}
        if (currentIndex >= activePoints.length - 1) {{
          selectPoint(0);
        }}
        const speedMultiplier = parseFloat(speedSelect.value) || 1;
        const delayMs = Math.max(100, Math.round(800 / speedMultiplier));
        timerId = setInterval(() => {{
          if (currentIndex >= activePoints.length - 1) {{
            stopPlayback();
            return;
          }}
          selectPoint(currentIndex + 1);
        }}, delayMs);
      }}

      vehicleSelect.addEventListener("change", () => {{
        selectVehicle(vehicleSelect.value);
      }});
      btnPlay.addEventListener("click", startPlayback);
      btnPause.addEventListener("click", stopPlayback);
      btnReset.addEventListener("click", () => {{
        stopPlayback();
        selectPoint(0);
      }});
      speedSelect.addEventListener("change", () => {{
        if (timerId !== null) {{
          startPlayback();
        }}
      }});
      slider.addEventListener("input", () => {{
        stopPlayback();
        selectPoint(parseInt(slider.value, 10) || 0);
      }});

      selectVehicle(VEHICLE_ORDER[0]);
    }})();
  </script>
</body>
</html>
"""


def _is_same_target(in_path: Path, out_path: Path) -> bool:
    """Return True if two paths refer to the same file (via resolution or samefile)."""
    if in_path.resolve() == out_path.resolve():
        return True
    if in_path.exists() and out_path.exists():
        try:
            return in_path.samefile(out_path)
        except OSError:
            return False
    return False


def visualize_csv_to_html(
    csv_path: Union[str, Path],
    html_path: Optional[Union[str, Path]] = None,
    monitor: Optional[VehicleMonitor] = None,
    alert_config: Optional[AlertConfig] = None,
) -> Path:
    """Read a recorded telemetry CSV and write a standalone offline HTML route report."""
    in_path = Path(csv_path)
    out_path = Path(html_path) if html_path is not None else in_path.with_suffix(".html")
    if html_path is not None and not str(html_path).strip():
        raise TelemetryWriteError("Output HTML file path must not be empty.")
    if _is_same_target(in_path, out_path):
        raise TelemetryWriteError(
            f"Output HTML path '{out_path}' must not overwrite input CSV '{csv_path}'."
        )

    snapshots = read_telemetry_csv(csv_path)
    html_content = generate_route_html(snapshots, monitor=monitor, alert_config=alert_config)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html_content, encoding="utf-8")
    except OSError as exc:
        raise TelemetryWriteError(
            f"Failed to write HTML visualization to '{out_path}': {exc}"
        ) from exc

    return out_path
