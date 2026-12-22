"""Local live-updating HTTP GPS monitoring server and web dashboard."""

import argparse
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any, Optional

from telematics.engine_control import InvalidStateTransitionError, SimulatedEngineController
from telematics.models import EngineState, TelemetrySnapshot
from telematics.monitoring import AlertConfig, GeofenceConfig, VehicleMonitor, haversine_distance_m
from telematics.nmea import NMEAError, parse_rmc_to_telemetry
from telematics.notifications import SimulatedNotifier
from telematics.simulator import GPSSimulator
from telematics.validator import ValidationError


CHH_SAMBHAJINAGAR_CENTER = (19.8762, 75.3433)

CHH_SAMBHAJINAGAR_POLICE_STATIONS: tuple[dict[str, Any], ...] = (
    {"name": "Kranti Chowk Police Station", "area": "Kranti Chowk", "latitude": 19.8742, "longitude": 75.3372},
    {"name": "Osmanpura Police Station", "area": "Osmanpura", "latitude": 19.8665, "longitude": 75.3298},
    {"name": "Jawahar Nagar Police Station", "area": "Jawahar Nagar", "latitude": 19.8698, "longitude": 75.3495},
    {"name": "CIDCO Police Station", "area": "CIDCO N-5", "latitude": 19.8778, "longitude": 75.3625},
    {"name": "City Chowk Police Station", "area": "City Chowk", "latitude": 19.8875, "longitude": 75.3265},
    {"name": "Mukundwadi Police Station", "area": "Mukundwadi", "latitude": 19.8730, "longitude": 75.3820},
    {"name": "Begumpura Police Station", "area": "Begumpura", "latitude": 19.8950, "longitude": 75.3185},
    {"name": "MIDC Waluj Police Station", "area": "Waluj", "latitude": 19.8405, "longitude": 75.2495},
)

# Road-aligned loop along Chh. Sambhajinagar's main arterial roads (Jalna Rd & Adalat Rd)
CHH_SAMBHAJINAGAR_ROUTE: tuple[tuple[float, float], ...] = (
    (19.8742, 75.3372),  # Kranti Chowk
    (19.8750, 75.3422),  # Mondha Naka (Jalna Rd)
    (19.8758, 75.3468),  # Amarpreet (Jalna Rd)
    (19.8766, 75.3515),  # Seven Hills Flyover (Jalna Rd)
    (19.8774, 75.3568),  # Akashwani Chowk (Jalna Rd)
    (19.8781, 75.3622),  # CIDCO Bus Stand (Jalna Rd)
    (19.8788, 75.3695),  # Prozone / Town Centre (Jalna Rd)
    (19.8781, 75.3622),  # Return West on Jalna Rd -> CIDCO
    (19.8774, 75.3568),  # Akashwani Chowk
    (19.8766, 75.3515),  # Seven Hills
    (19.8758, 75.3468),  # Amarpreet
    (19.8750, 75.3422),  # Mondha Naka
    (19.8742, 75.3372),  # Kranti Chowk
    (19.8708, 75.3340),  # Adalat Road
    (19.8665, 75.3298),  # Osmanpura Circle
    (19.8708, 75.3340),  # Return North on Adalat Road
)


def find_nearby_police_stations(
    latitude: float,
    longitude: float,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return the closest Chh. Sambhajinagar police stations sorted by Haversine distance."""
    ranked: list[dict[str, Any]] = []
    for station in CHH_SAMBHAJINAGAR_POLICE_STATIONS:
        dist_m = haversine_distance_m(
            latitude,
            longitude,
            float(station["latitude"]),
            float(station["longitude"]),
        )
        ranked.append(
            {
                "name": station["name"],
                "area": station["area"],
                "latitude": station["latitude"],
                "longitude": station["longitude"],
                "distance_m": round(dist_m, 1),
                "distance_km": round(dist_m / 1000.0, 2),
            }
        )
    ranked.sort(key=lambda s: float(s["distance_m"]))
    return ranked[:limit]


class LiveTelematicsHub:
    """Thread-safe state container for live HTTP GPS ingestion and dashboard polling."""

    def __init__(
        self,
        alert_config: Optional[AlertConfig] = None,
        max_points_per_vehicle: int = 100,
    ) -> None:
        self._lock = threading.Lock()
        self.monitor = VehicleMonitor(config=alert_config)
        self.notifier = SimulatedNotifier(channel="live_http")
        self._routes: dict[str, deque[TelemetrySnapshot]] = {}
        self._engines: dict[str, SimulatedEngineController] = {}
        self._max_points = max_points_per_vehicle
        self._sim_running = False
        self._sim_seg_idx = 0
        self._sim_seg_offset_m = 0.0
        self._sim = GPSSimulator(
            vehicle_id="VEH-SIM-01",
            latitude=CHH_SAMBHAJINAGAR_ROUTE[0][0],
            longitude=CHH_SAMBHAJINAGAR_ROUTE[0][1],
            speed_kmh=36.0,
            seed=42,
        )

    def _engine_for(self, vehicle_id: str) -> SimulatedEngineController:
        if vehicle_id not in self._engines:
            self._engines[vehicle_id] = SimulatedEngineController()
        return self._engines[vehicle_id]

    def ingest_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and ingest a telemetry JSON dict under lock."""
        with self._lock:
            vid = str(payload.get("vehicle_id", "")).strip()
            default_state = self._engine_for(vid).state if vid else EngineState.UNLOCKED
            snapshot, _ = self.monitor.ingest(payload, default_engine_state=default_state)
            vid = snapshot.record.vehicle_id
            # Keep simulated controller aligned if payload explicitly supplied state
            eng = self._engine_for(vid)
            if snapshot.engine_state != eng.state:
                try:
                    eng.transition_to(snapshot.engine_state, reason="telemetry payload")
                except InvalidStateTransitionError:
                    pass

            if vid not in self._routes:
                self._routes[vid] = deque(maxlen=self._max_points)
            self._routes[vid].append(snapshot)

            alerts_now = self.monitor.all_alerts()
            self.notifier.process_alerts(alerts_now)
            return {
                "status": "ok",
                "vehicle_id": vid,
                "timestamp": snapshot.record.timestamp.isoformat(),
                "alerts": [a.alert_type.value for a in alerts_now.get(vid, [])],
            }

    def set_simulated_engine(self, vehicle_id: str, target_state: EngineState) -> str:
        """Toggle simulated engine state (no physical hardware)."""
        with self._lock:
            eng = self._engine_for(vehicle_id)
            if eng.state != target_state:
                eng.transition_to(target_state, reason="live web UI")
            return eng.state.value

    def step_simulator(self) -> None:
        """Advance the built-in Chh. Sambhajinagar road-aligned simulator by 1 second."""
        with self._lock:
            if not self._sim_running:
                return
            eng = self._engine_for(self._sim.vehicle_id)
            if eng.state == EngineState.LOCKED:
                payload = self._sim.step(dt_seconds=1.0, engine_state=eng.state)
            else:
                # Move at ~36 km/h (10 m/s) along the road segments
                speed_kmh = 36.0
                step_m = speed_kmh / 3.6
                remaining = step_m
                while remaining > 0.0:
                    lat1, lon1 = CHH_SAMBHAJINAGAR_ROUTE[self._sim_seg_idx]
                    next_idx = (self._sim_seg_idx + 1) % len(CHH_SAMBHAJINAGAR_ROUTE)
                    lat2, lon2 = CHH_SAMBHAJINAGAR_ROUTE[next_idx]
                    seg_len_m = max(1.0, haversine_distance_m(lat1, lon1, lat2, lon2))
                    avail = seg_len_m - self._sim_seg_offset_m
                    if remaining < avail:
                        self._sim_seg_offset_m += remaining
                        remaining = 0.0
                    else:
                        remaining -= avail
                        self._sim_seg_idx = next_idx
                        self._sim_seg_offset_m = 0.0

                lat1, lon1 = CHH_SAMBHAJINAGAR_ROUTE[self._sim_seg_idx]
                next_idx = (self._sim_seg_idx + 1) % len(CHH_SAMBHAJINAGAR_ROUTE)
                lat2, lon2 = CHH_SAMBHAJINAGAR_ROUTE[next_idx]
                seg_len_m = max(1.0, haversine_distance_m(lat1, lon1, lat2, lon2))
                frac = self._sim_seg_offset_m / seg_len_m
                cur_lat = lat1 + (lat2 - lat1) * frac
                cur_lon = lon1 + (lon2 - lon1) * frac
                self._sim.latitude = cur_lat
                self._sim.longitude = cur_lon
                now_ts = datetime.now(timezone.utc)
                payload = {
                    "vehicle_id": self._sim.vehicle_id,
                    "timestamp": now_ts.isoformat(),
                    "latitude": round(cur_lat, 6),
                    "longitude": round(cur_lon, 6),
                    "speed_kmh": speed_kmh,
                }
            payload["ignition_state"] = eng.state.value
        self.ingest_payload(payload)

    def set_simulator_running(self, running: bool) -> bool:
        with self._lock:
            self._sim_running = bool(running)
            return self._sim_running

    def get_state(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of all vehicles, alerts, and notifications."""
        with self._lock:
            alerts_map = self.monitor.all_alerts()
            vehicles: dict[str, Any] = {}
            for vid in sorted(self._routes):
                pts = list(self._routes[vid])
                latest = pts[-1]
                eng_state = self._engine_for(vid).state.value
                nearby_police = find_nearby_police_stations(
                    latest.record.latitude, latest.record.longitude, limit=3
                )
                vehicles[vid] = {
                    "vehicle_id": vid,
                    "engine_state": eng_state,
                    "latest": {
                        "timestamp": latest.record.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "latitude": round(latest.record.latitude, 6),
                        "longitude": round(latest.record.longitude, 6),
                        "speed_kmh": round(latest.record.speed_kmh, 2),
                        "engine_state": latest.engine_state.value,
                    },
                    "nearest_police_station": nearby_police[0] if nearby_police else None,
                    "nearby_police_stations": nearby_police,
                    "points": [
                        {
                            "timestamp": p.record.timestamp.strftime("%H:%M:%S"),
                            "latitude": round(p.record.latitude, 6),
                            "longitude": round(p.record.longitude, 6),
                            "speed_kmh": round(p.record.speed_kmh, 2),
                            "engine_state": p.engine_state.value,
                        }
                        for p in pts
                    ],
                    "alerts": [
                        {"type": a.alert_type.value, "message": a.message}
                        for a in alerts_map.get(vid, [])
                    ],
                }

            return {
                "server_time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "sim_running": self._sim_running,
                "overspeed_limit": self.monitor.config.overspeed_kmh,
                "city": "Chhatrapati Sambhajinagar",
                "police_stations": list(CHH_SAMBHAJINAGAR_POLICE_STATIONS),
                "vehicles": vehicles,
                "notifications": [
                    {
                        "timestamp": n.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
                        "vehicle_id": n.vehicle_id,
                        "alert_type": n.alert_type.value,
                        "status": n.status,
                        "subject": n.subject,
                    }
                    for n in self.notifier.history[-15:]
                ],
            }


LIVE_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Online GPS Vehicle Monitoring Dashboard</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 20px; background: #f8fafc; color: #0f172a; }
    .container { max-width: 980px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; }
    h1 { margin: 0 0 4px 0; font-size: 22px; }
    .subtitle { margin: 0 0 16px 0; color: #475569; font-size: 13px; }
    .toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; background: #f1f5f9; padding: 12px; border-radius: 8px; margin-bottom: 14px; }
    button { background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 7px 12px; font-size: 13px; font-weight: 600; cursor: pointer; }
    button.secondary { background: #475569; }
    button.danger { background: #dc2626; }
    button.success { background: #16a34a; }
    select { padding: 6px 10px; border-radius: 6px; border: 1px solid #cbd5e1; font-size: 13px; }
    .banner { padding: 10px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; margin-bottom: 14px; }
    .banner-ok { background: #f0fdf4; color: #166534; border: 1px solid #bbf7d0; }
    .banner-alert { background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-bottom: 16px; }
    .card { background: #f1f5f9; border-radius: 8px; padding: 10px 12px; }
    .label { font-size: 11px; color: #64748b; text-transform: uppercase; }
    .val { font-size: 15px; font-weight: 700; margin-top: 3px; }
    .svg-wrap { border: 1px solid #cbd5e1; border-radius: 8px; overflow: hidden; margin-bottom: 16px; }
    #map { width: 100%; height: 400px; border: 1px solid #cbd5e1; border-radius: 8px; margin-bottom: 16px; }
    .table-wrap { overflow-x: auto; margin-bottom: 16px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid #e2e8f0; }
    th { background: #f8fafc; }
    pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px; font-size: 12px; overflow-x: auto; }
  </style>
</head>
<body>
  <div class="container">
    <h1>Online GPS Vehicle Monitoring &mdash; Chhatrapati Sambhajinagar</h1>
    <p class="subtitle">Real-Time Speed, GPS Location &amp; Nearby Police Stations (<code>/api/telemetry</code>, <code>/api/nmea</code>, Browser GPS) &mdash; Ignition controls remain software-simulated</p>

    <div class="toolbar">
      <label for="veh-select"><strong>Vehicle:</strong></label>
      <select id="veh-select"></select>
      <button id="btn-sim" type="button">Toggle Sim Stream</button>
      <button id="btn-browser-gps" type="button" class="success">Stream Browser GPS</button>
      <button id="btn-lock" type="button" class="danger">Simulate Lock</button>
      <button id="btn-unlock" type="button" class="secondary">Simulate Unlock</button>
      <span id="server-clock" style="margin-left:auto;font-size:12px;color:#475569;"></span>
    </div>

    <div id="alert-banner" class="banner banner-ok">Waiting for live GPS telemetry...</div>

    <div class="cards">
      <div class="card"><div class="label">Vehicle ID</div><div class="val" id="c-vid">-</div></div>
      <div class="card"><div class="label">Real-Time Speed</div><div class="val" id="c-speed" style="color:#2563eb;">-</div></div>
      <div class="card"><div class="label">Real-Time GPS Location</div><div class="val" id="c-coords">-</div></div>
      <div class="card"><div class="label">Nearest Police Station</div><div class="val" id="c-police" style="color:#0f766e;">-</div></div>
      <div class="card"><div class="label">Last Update</div><div class="val" id="c-ts">-</div></div>
      <div class="card"><div class="label">Ignition (Simulated)</div><div class="val" id="c-ign">-</div></div>
    </div>

    <div id="map"></div>
    <div id="svg-fallback" class="svg-wrap" style="display:none;">
      <svg id="route-svg" viewBox="0 0 800 360" width="100%" height="auto" xmlns="http://www.w3.org/2000/svg">
        <rect x="0" y="0" width="800" height="360" fill="#f8fafc" />
        <rect x="40" y="30" width="720" height="300" fill="#fff" stroke="#cbd5e1" />
        <polyline id="route-line" fill="none" stroke="#2563eb" stroke-width="2.5" points="" />
        <g id="route-dots"></g>
        <circle id="live-dot" cx="400" cy="180" r="8" fill="#16a34a" stroke="#1d4ed8" stroke-width="3" />
      </svg>
    </div>

    <div class="table-wrap">
      <table>
        <thead><tr><th>Nearby Police Station (Chh. Sambhajinagar)</th><th>Area</th><th>Coordinates</th><th>Distance</th></tr></thead>
        <tbody id="police-body"></tbody>
      </table>
    </div>

    <div class="table-wrap">
      <table>
        <thead><tr><th>Timestamp (UTC)</th><th>Vehicle</th><th>Alert</th><th>Status</th><th>Subject</th></tr></thead>
        <tbody id="notif-body"></tbody>
      </table>
    </div>

    <details>
      <summary style="cursor:pointer;font-size:13px;font-weight:600;color:#334155;">Send Live GPS Coordinates via HTTP API (curl / ESP32)</summary>
      <pre>curl -X POST http://127.0.0.1:8085/api/telemetry -H "Content-Type: application/json" -d '{"vehicle_id":"VEH-LIVE","timestamp":"2026-12-20T16:25:00Z","latitude":12.9716,"longitude":77.5946,"speed_kmh":42.5}'</pre>
    </details>
  </div>

  <script>
    const vehSelect = document.getElementById("veh-select");
    const btnSim = document.getElementById("btn-sim");
    const btnBrowserGps = document.getElementById("btn-browser-gps");
    const btnLock = document.getElementById("btn-lock");
    const btnUnlock = document.getElementById("btn-unlock");
    let geoWatchId = null;
    let simRunning = false;
    let map = null;
    let mapPolyline = null;
    let mapMarker = null;
    let policeLinkLine = null;
    let policeLayer = null;
    let policePlotted = false;
    let lastCenteredVid = null;

    if (typeof L !== "undefined") {
      map = L.map("map").setView([19.8762, 75.3433], 14);
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap contributors"
      }).addTo(map);
      policeLayer = L.layerGroup().addTo(map);
      mapPolyline = L.polyline([], { color: "#2563eb", weight: 3.5 }).addTo(map);
      policeLinkLine = L.polyline([], { color: "#0f766e", weight: 2, dashArray: "6,6" }).addTo(map);
      mapMarker = L.circleMarker([19.8762, 75.3433], {
        radius: 9, color: "#1d4ed8", weight: 3, fillColor: "#16a34a", fillOpacity: 1
      }).addTo(map);
    } else {
      document.getElementById("map").style.display = "none";
      document.getElementById("svg-fallback").style.display = "block";
    }

    async function postJson(url, data) {
      await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
      await refresh();
    }

    function project(points) {
      const lats = points.map(p => p.latitude), lons = points.map(p => p.longitude);
      const minLat = Math.min(...lats), maxLat = Math.max(...lats);
      const minLon = Math.min(...lons), maxLon = Math.max(...lons);
      const spanLat = maxLat - minLat, spanLon = maxLon - minLon;
      return points.map(p => {
        const x = spanLon === 0 ? 400 : 40 + ((p.longitude - minLon) / spanLon) * 720;
        const y = spanLat === 0 ? 180 : 330 - ((p.latitude - minLat) / spanLat) * 300;
        return { x: x.toFixed(1), y: y.toFixed(1), state: p.engine_state };
      });
    }

    async function refresh() {
      const res = await fetch("/api/state");
      const state = await res.json();
      simRunning = state.sim_running;
      btnSim.textContent = simRunning ? "Stop Sim Stream" : "Start Sim Stream";
      document.getElementById("server-clock").textContent = "Server: " + state.server_time_utc;

      const vids = Object.keys(state.vehicles);
      const current = vehSelect.value;
      vehSelect.innerHTML = vids.map(v => `<option value="${v}">${v}</option>`).join("");
      if (vids.includes(current)) vehSelect.value = current;

      if (map && !policePlotted && Array.isArray(state.police_stations)) {
        state.police_stations.forEach(ps => {
          L.circleMarker([ps.latitude, ps.longitude], {
            radius: 7, color: "#0f766e", weight: 2, fillColor: "#14b8a6", fillOpacity: 0.9
          }).bindPopup(`<b>${ps.name}</b><br>${ps.area}, Chh. Sambhajinagar`).addTo(policeLayer);
        });
        policePlotted = true;
      }

      const activeVid = vehSelect.value || vids[0];
      if (activeVid && state.vehicles[activeVid]) {
        const v = state.vehicles[activeVid];
        document.getElementById("c-vid").textContent = v.vehicle_id;
        document.getElementById("c-ts").textContent = v.latest.timestamp;
        document.getElementById("c-coords").textContent = v.latest.latitude + ", " + v.latest.longitude;
        document.getElementById("c-speed").textContent = v.latest.speed_kmh + " km/h";
        document.getElementById("c-ign").textContent = v.engine_state;
        const np = v.nearest_police_station;
        document.getElementById("c-police").textContent = np
          ? `${np.name} (${np.distance_m < 1000 ? np.distance_m + " m" : np.distance_km + " km"})`
          : "-";

        document.getElementById("police-body").innerHTML = (v.nearby_police_stations || []).map(ps =>
          `<tr><td><strong>${ps.name}</strong></td><td>${ps.area}</td><td>${ps.latitude.toFixed(4)}, ${ps.longitude.toFixed(4)}</td><td>${ps.distance_m < 1000 ? ps.distance_m + " m" : ps.distance_km + " km"}</td></tr>`
        ).join("");

        const banner = document.getElementById("alert-banner");
        if (v.alerts.length) {
          banner.className = "banner banner-alert";
          banner.textContent = v.alerts.map(a => `[${a.type}] ${a.message}`).join(" | ");
        } else {
          banner.className = "banner banner-ok";
          banner.textContent = `No active alerts for ${v.vehicle_id}`;
        }

        const coords = project(v.points);
        document.getElementById("route-line").setAttribute("points", coords.map(c => `${c.x},${c.y}`).join(" "));
        const dots = document.getElementById("route-dots");
        dots.innerHTML = "";
        coords.forEach(c => {
          const el = document.createElementNS("http://www.w3.org/2000/svg", "circle");
          el.setAttribute("cx", c.x); el.setAttribute("cy", c.y); el.setAttribute("r", "4");
          el.setAttribute("fill", c.state === "LOCKED" ? "#dc2626" : "#16a34a");
          dots.appendChild(el);
        });
        const last = coords[coords.length - 1];
        const liveDot = document.getElementById("live-dot");
        liveDot.setAttribute("cx", last.x); liveDot.setAttribute("cy", last.y);
        liveDot.setAttribute("fill", last.state === "LOCKED" ? "#dc2626" : "#16a34a");

        if (map && v.points.length) {
          const latlngs = v.points.map(p => [p.latitude, p.longitude]);
          const latestLatLng = latlngs[latlngs.length - 1];
          mapPolyline.setLatLngs(latlngs);
          mapMarker.setLatLng(latestLatLng);
          mapMarker.setStyle({ fillColor: v.engine_state === "LOCKED" ? "#dc2626" : "#16a34a" });
          mapMarker.bindPopup(`<b>${v.vehicle_id}</b><br>${v.latest.speed_kmh} km/h (${v.engine_state})`);
          if (v.nearest_police_station) {
            policeLinkLine.setLatLngs([
              latestLatLng,
              [v.nearest_police_station.latitude, v.nearest_police_station.longitude]
            ]);
          }
          if (lastCenteredVid !== activeVid) {
            map.setView(latestLatLng, 15);
            lastCenteredVid = activeVid;
          } else {
            map.panTo(latestLatLng);
          }
        }
      }

      document.getElementById("notif-body").innerHTML = state.notifications.slice().reverse().map(n =>
        `<tr><td>${n.timestamp}</td><td>${n.vehicle_id}</td><td>${n.alert_type}</td><td>${n.status}</td><td>${n.subject}</td></tr>`
      ).join("");
    }

    btnSim.addEventListener("click", () => postJson("/api/sim/toggle", { running: !simRunning }));
    btnLock.addEventListener("click", () => vehSelect.value && postJson("/api/engine", { vehicle_id: vehSelect.value, state: "LOCKED" }));
    btnUnlock.addEventListener("click", () => vehSelect.value && postJson("/api/engine", { vehicle_id: vehSelect.value, state: "UNLOCKED" }));
    btnBrowserGps.addEventListener("click", () => {
      if (geoWatchId !== null) {
        navigator.geolocation.clearWatch(geoWatchId);
        geoWatchId = null;
        btnBrowserGps.textContent = "Stream Browser GPS";
        return;
      }
      if (!navigator.geolocation) { alert("Geolocation not supported in this browser."); return; }
      btnBrowserGps.textContent = "Stop Browser GPS";
      geoWatchId = navigator.geolocation.watchPosition(pos => {
        postJson("/api/telemetry", {
          vehicle_id: "VEH-BROWSER",
          timestamp: new Date(pos.timestamp).toISOString(),
          latitude: pos.coords.latitude,
          longitude: pos.coords.longitude,
          speed_kmh: pos.coords.speed ? +(pos.coords.speed * 3.6).toFixed(2) : 0.0
        });
      }, err => alert("GPS error: " + err.message), { enableHighAccuracy: true });
    });

    setInterval(refresh, 1000);
    refresh();
  </script>
</body>
</html>
"""


def make_handler(hub: LiveTelematicsHub):
    """Create a BaseHTTPRequestHandler bound to hub."""

    class TelematicsHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep server stdout clean

        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                body = LIVE_DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path in ("/fleet_telemetry.html", "/demo_telemetry.html"):
                static_path = Path(__file__).resolve().parent.parent / "data" / self.path.lstrip("/")
                if static_path.exists():
                    body = static_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Report not found"})
            elif self.path == "/api/state":
                self._send_json(HTTPStatus.OK, hub.get_state())
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            try:
                body = self._read_json()
                if self.path == "/api/telemetry":
                    result = hub.ingest_payload(body)
                    self._send_json(HTTPStatus.OK, result)
                elif self.path == "/api/nmea":
                    sentence = str(body.get("sentence", ""))
                    vid = str(body.get("vehicle_id", "VEH-NMEA-LIVE"))
                    parsed = parse_rmc_to_telemetry(sentence, vehicle_id=vid)
                    result = hub.ingest_payload(parsed)
                    self._send_json(HTTPStatus.OK, result)
                elif self.path == "/api/engine":
                    vid = str(body.get("vehicle_id", "")).strip()
                    if not vid:
                        raise ValueError("vehicle_id is required.")
                    state = EngineState(str(body.get("state", "")).strip().upper())
                    new_state = hub.set_simulated_engine(vid, state)
                    self._send_json(HTTPStatus.OK, {"vehicle_id": vid, "engine_state": new_state})
                elif self.path == "/api/sim/toggle":
                    running = hub.set_simulator_running(bool(body.get("running", True)))
                    self._send_json(HTTPStatus.OK, {"sim_running": running})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except (ValidationError, NMEAError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    return TelematicsHTTPHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the live online GPS monitoring server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8085)
    parser.add_argument("--overspeed-kmh", type=float, default=80.0)
    parser.add_argument("--stale-seconds", type=float, default=30.0)
    parser.add_argument("--no-sim", action="store_true", help="Start without automatic simulated stream.")
    args = parser.parse_args()

    hub = LiveTelematicsHub(
        alert_config=AlertConfig(
            overspeed_kmh=args.overspeed_kmh,
            stale_after_seconds=args.stale_seconds,
        )
    )
    if not args.no_sim:
        hub.set_simulator_running(True)

    stop_event = threading.Event()

    def _sim_loop() -> None:
        while not stop_event.is_set():
            hub.step_simulator()
            stop_event.wait(1.0)

    sim_thread = threading.Thread(target=_sim_loop, daemon=True)
    sim_thread.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(hub))
    print(f"Live Online GPS Dashboard running at http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
