"""Unit tests for GPS validation, simulation, state transitions, and local display."""

import csv
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from telematics.acceptance import (
    AcceptanceThresholds,
    evaluate_synchronized_samples,
    run_local_acceptance_suite,
)
from telematics.adapters import (
    CSVTelemetryAdapter,
    InfluxDBTelemetryAdapter,
    InMemoryTelemetryAdapter,
    StorageAdapterError,
)
from telematics.analytics import compute_route_analytics, query_and_analyze_route
from telematics.display import LocalTelemetryDisplay
from telematics.engine_control import InvalidStateTransitionError, SimulatedEngineController
from telematics.main import run_demo, run_fleet_demo, run_nmea_demo, run_stale_demo
from telematics.models import EngineState, TelemetrySnapshot
from telematics.monitoring import (
    AlertConfig,
    AlertType,
    GeofenceConfig,
    VehicleMonitor,
    haversine_distance_m,
    ingest_telemetry_json,
)
from telematics.nmea import (
    NMEAChecksumError,
    NMEAMissingFixError,
    NMEAParseError,
    compute_nmea_checksum,
    load_nmea_file,
    parse_rmc_to_telemetry,
)
from telematics.notifications import SimulatedNotifier, format_alert_notification
from telematics.simulator import GPSSimulator
from telematics.storage import CSVTelemetryWriter, TelemetryReadError, TelemetryWriteError, read_telemetry_csv
from telematics.validator import ValidationError, parse_and_validate_gps
from telematics.visualizer import group_snapshots_by_vehicle, visualize_csv_to_html


class TestGPSValidation(unittest.TestCase):
    """Tests for GPS record parsing and validation."""

    def _valid_payload(self) -> dict:
        return {
            "vehicle_id": "VEH-101",
            "timestamp": "2026-12-20T14:30:00Z",
            "latitude": 12.9716,
            "longitude": 77.5946,
            "speed_kmh": 42.5,
        }

    def test_valid_dict_and_json_payload(self) -> None:
        payload = self._valid_payload()
        record_from_dict = parse_and_validate_gps(payload)
        record_from_json = parse_and_validate_gps(json.dumps(payload))

        self.assertEqual(record_from_dict, record_from_json)
        self.assertEqual(record_from_dict.vehicle_id, "VEH-101")
        self.assertEqual(record_from_dict.timestamp.tzinfo, timezone.utc)
        self.assertAlmostEqual(record_from_dict.latitude, 12.9716)
        self.assertAlmostEqual(record_from_dict.longitude, 77.5946)
        self.assertAlmostEqual(record_from_dict.speed_kmh, 42.5)

    def test_invalid_coordinates_rejected(self) -> None:
        invalid_cases = [
            ("latitude", -90.0001),
            ("latitude", 90.0001),
            ("latitude", float("nan")),
            ("latitude", float("inf")),
            ("latitude", True),
            ("latitude", "not-a-number"),
            ("longitude", -180.0001),
            ("longitude", 180.0001),
            ("longitude", float("-inf")),
            ("longitude", False),
            ("longitude", None),
        ]
        for field, bad_value in invalid_cases:
            with self.subTest(field=field, bad_value=bad_value):
                payload = self._valid_payload()
                payload[field] = bad_value
                with self.assertRaises(ValidationError):
                    parse_and_validate_gps(payload)

    def test_invalid_timestamps_rejected(self) -> None:
        invalid_timestamps = [
            "",
            "   ",
            "2026-13-45T99:00:00Z",
            "not-a-timestamp",
            "2026-12-20T14:30:00",  # missing timezone
            datetime(2026, 12, 20, 14, 30, 0),  # naive datetime
            1234567890,
            None,
        ]
        for bad_ts in invalid_timestamps:
            with self.subTest(bad_ts=bad_ts):
                payload = self._valid_payload()
                payload["timestamp"] = bad_ts
                with self.assertRaises(ValidationError):
                    parse_and_validate_gps(payload)

    def test_invalid_speed_vehicle_id_and_json(self) -> None:
        payload = self._valid_payload()
        payload["speed_kmh"] = -1.0
        with self.assertRaises(ValidationError):
            parse_and_validate_gps(payload)

        payload = self._valid_payload()
        payload["vehicle_id"] = "   "
        with self.assertRaises(ValidationError):
            parse_and_validate_gps(payload)

        with self.assertRaises(ValidationError):
            parse_and_validate_gps("{bad json")


class TestSimulatedEngineController(unittest.TestCase):
    """Tests for simulated engine lock/unlock state transitions."""

    def test_valid_transitions_and_audit_history(self) -> None:
        controller = SimulatedEngineController()
        self.assertEqual(controller.state, EngineState.UNLOCKED)

        controller.lock(reason="immobilize test")
        self.assertEqual(controller.state, EngineState.LOCKED)

        controller.unlock(reason="resume test")
        self.assertEqual(controller.state, EngineState.UNLOCKED)

        self.assertEqual(len(controller.history), 2)
        self.assertEqual(controller.history[0].from_state, EngineState.UNLOCKED)
        self.assertEqual(controller.history[0].to_state, EngineState.LOCKED)
        self.assertEqual(controller.history[1].from_state, EngineState.LOCKED)
        self.assertEqual(controller.history[1].to_state, EngineState.UNLOCKED)

    def test_invalid_and_redundant_transitions_rejected(self) -> None:
        controller = SimulatedEngineController(initial_state=EngineState.UNLOCKED)

        with self.assertRaises(InvalidStateTransitionError):
            controller.unlock(reason="already unlocked")

        controller.lock()
        with self.assertRaises(InvalidStateTransitionError):
            controller.lock(reason="already locked")

        with self.assertRaises(InvalidStateTransitionError):
            controller.transition_to("LOCKED")  # type: ignore[arg-type]

        with self.assertRaises(InvalidStateTransitionError):
            SimulatedEngineController(initial_state="INVALID")  # type: ignore[arg-type]


class TestSimulatorAndDisplay(unittest.TestCase):
    """Tests for GPS simulator behavior and local display rendering."""

    def test_simulator_stops_when_engine_locked(self) -> None:
        sim = GPSSimulator(vehicle_id="VEH-202", seed=7)
        raw_unlocked = sim.step(dt_seconds=1.0, engine_state=EngineState.UNLOCKED)
        rec_unlocked = parse_and_validate_gps(raw_unlocked)
        self.assertGreater(rec_unlocked.speed_kmh, 0.0)

        raw_locked = sim.step(dt_seconds=1.0, engine_state=EngineState.LOCKED)
        rec_locked = parse_and_validate_gps(raw_locked)
        self.assertEqual(rec_locked.speed_kmh, 0.0)
        self.assertAlmostEqual(rec_locked.latitude, rec_unlocked.latitude)
        self.assertAlmostEqual(rec_locked.longitude, rec_unlocked.longitude)

    def test_display_renders_latest_and_history(self) -> None:
        buf = io.StringIO()
        display = run_demo(
            vehicle_id="VEH-DEMO",
            steps=5,
            interval=0.0,
            seed=12,
            lock_at=3,
            unlock_at=5,
            output_stream=buf,
        )
        self.assertEqual(len(display.history), 5)
        rendered = display.render()
        self.assertIn("VEH-DEMO", rendered)
        self.assertIn("LATEST POSITION & STATUS", rendered)
        self.assertIn("UPDATE HISTORY", rendered)
        self.assertIn("LOCKED", rendered)
        self.assertIn("UNLOCKED", rendered)

    def test_live_rendering_updates_every_step(self) -> None:
        buf = io.StringIO()
        run_demo(
            vehicle_id="VEH-LIVE",
            steps=4,
            interval=0.0,
            seed=99,
            lock_at=2,
            unlock_at=4,
            clear_screen=False,
            output_stream=buf,
        )
        output = buf.getvalue()
        self.assertEqual(output.count("VEHICLE TELEMATICS DASHBOARD"), 4)
        for step_num in range(1, 5):
            self.assertIn(f"UPDATE HISTORY (latest {step_num} of {step_num} total)", output)

        clear_buf = io.StringIO()
        run_demo(
            vehicle_id="VEH-CLR",
            steps=2,
            interval=0.0,
            seed=1,
            lock_at=None,
            unlock_at=None,
            clear_screen=True,
            output_stream=clear_buf,
        )
        self.assertEqual(clear_buf.getvalue().count("\033[2J\033[H"), 2)

    def test_history_limit_caps_at_latest_10_and_max_history(self) -> None:
        buf = io.StringIO()
        display = run_demo(
            vehicle_id="VEH-HIST",
            steps=14,
            interval=0.0,
            seed=5,
            lock_at=6,
            unlock_at=10,
            output_stream=buf,
        )
        self.assertEqual(display.total_updates, 14)
        rendered = display.render()  # default history_limit=10
        self.assertIn("UPDATE HISTORY (latest 10 of 14 total)", rendered)

        history_section = rendered.split("UPDATE HISTORY", 1)[1]
        data_rows = [
            line for line in history_section.splitlines() if line.strip() and line.strip()[0].isdigit()
        ]
        self.assertEqual(len(data_rows), 10)
        self.assertTrue(data_rows[0].strip().startswith("5 "))
        self.assertTrue(data_rows[-1].strip().startswith("14 "))

        with self.assertRaises(ValueError):
            display.render(history_limit=0)

        bounded = LocalTelemetryDisplay(max_history=5)
        for snap in display.history:
            bounded.record(snap)
        self.assertEqual(len(bounded.history), 5)
        self.assertEqual(bounded.total_updates, 14)
        bounded_rendered = bounded.render(history_limit=10)
        self.assertIn("UPDATE HISTORY (latest 5 of 14 total)", bounded_rendered)


class TestCSVTelemetryPersistence(unittest.TestCase):
    """Tests for local CSV telemetry persistence and error handling."""

    def test_csv_headers_rows_and_live_dashboard_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "nested" / "telemetry.csv"
            buf = io.StringIO()
            run_demo(
                vehicle_id="VEH-CSV",
                steps=4,
                interval=0.0,
                seed=7,
                lock_at=2,
                unlock_at=4,
                output_stream=buf,
                output_file=str(csv_path),
            )

            self.assertEqual(buf.getvalue().count("VEHICLE TELEMATICS DASHBOARD"), 4)
            with csv_path.open(mode="r", newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle))

            self.assertEqual(rows[0], list(CSVTelemetryWriter.HEADERS))
            self.assertEqual(len(rows), 5)  # 1 header + 4 records
            self.assertEqual(rows[1][0], "VEH-CSV")
            self.assertEqual(rows[1][5], "UNLOCKED")
            self.assertEqual(rows[2][4], "0.00")
            self.assertEqual(rows[2][5], "LOCKED")
            self.assertEqual(rows[4][5], "UNLOCKED")

    def test_repeated_recording_appends_without_duplicate_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "telemetry.csv"
            buf = io.StringIO()
            run_demo(
                vehicle_id="VEH-R1",
                steps=3,
                interval=0.0,
                seed=1,
                lock_at=None,
                unlock_at=None,
                output_stream=buf,
                output_file=str(csv_path),
            )
            run_demo(
                vehicle_id="VEH-R2",
                steps=2,
                interval=0.0,
                seed=2,
                lock_at=None,
                unlock_at=None,
                output_stream=buf,
                output_file=str(csv_path),
            )

            with csv_path.open(mode="r", newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle))

            self.assertEqual(len(rows), 6)  # 1 header + 3 + 2 records
            header_count = sum(1 for row in rows if row == list(CSVTelemetryWriter.HEADERS))
            self.assertEqual(header_count, 1)
            self.assertEqual([r[0] for r in rows[1:]], ["VEH-R1", "VEH-R1", "VEH-R1", "VEH-R2", "VEH-R2"])

    def test_file_write_errors_raise_clear_exception(self) -> None:
        with self.assertRaises(TelemetryWriteError):
            CSVTelemetryWriter("   ")

        with tempfile.TemporaryDirectory() as tmpdir:
            # Pointing output_file at an existing directory must raise TelemetryWriteError
            with self.assertRaises(TelemetryWriteError) as ctx:
                run_demo(
                    vehicle_id="VEH-ERR",
                    steps=1,
                    interval=0.0,
                    output_stream=io.StringIO(),
                    output_file=tmpdir,
                )
            self.assertIn("Failed to write telemetry CSV", str(ctx.exception))


class TestOfflineRouteVisualization(unittest.TestCase):
    """Tests for offline HTML/SVG route generation, malformed CSVs, and header compatibility."""

    def test_generate_html_report_from_recorded_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "route.csv"
            run_demo(
                vehicle_id="VEH-VIS",
                steps=6,
                interval=0.0,
                seed=21,
                lock_at=3,
                unlock_at=5,
                output_stream=io.StringIO(),
                output_file=str(csv_path),
            )
            html_path = visualize_csv_to_html(csv_path)
            self.assertTrue(html_path.exists())
            content = html_path.read_text(encoding="utf-8")

            self.assertIn("<svg", content)
            self.assertIn("<polyline", content)
            self.assertEqual(content.count("<circle "), 9)  # 6 route points + START + END + vehicle-marker
            self.assertIn('id="vehicle-marker"', content)
            self.assertIn("START", content)
            self.assertIn("END", content)
            self.assertIn("VEH-VIS", content)
            self.assertIn("LOCKED", content)
            self.assertIn("UNLOCKED", content)
            self.assertIn('id="geo-map"', content)
            self.assertIn('id="svg-fallback"', content)
            self.assertIn('id="pb-distance"', content)
            self.assertIn("Map source: OpenStreetMap (Leaflet)", content)
            self.assertIn("Displaying raw recorded GPS readings (no map-snapping applied)", content)
            self.assertIn("<script>", content)

    def test_playback_controls_and_single_point_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "single.csv"
            run_demo(
                vehicle_id="VEH-ONE",
                steps=1,
                interval=0.0,
                seed=5,
                lock_at=None,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(csv_path),
            )
            html_path = visualize_csv_to_html(csv_path)
            content = html_path.read_text(encoding="utf-8")

            for element_id in (
                "btn-play",
                "btn-pause",
                "btn-reset",
                "speed-select",
                "timeline-slider",
                "step-counter",
                "pb-timestamp",
                "pb-coords",
                "pb-speed",
                "pb-engine",
                "vehicle-marker",
            ):
                self.assertIn(f'id="{element_id}"', content)

            self.assertIn(">0.5×<", content)
            self.assertIn(">1×<", content)
            self.assertIn(">2×<", content)
            self.assertIn('max="0"', content)
            self.assertIn("1 / 1", content)
            self.assertIn("slider.disabled = activePoints.length <= 1", content)

    def test_embedded_playback_js_executes_in_node(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("Node.js not available in environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_multi = Path(tmpdir) / "multi.csv"
            run_demo(
                vehicle_id="VEH-JS",
                steps=6,
                interval=0.0,
                seed=21,
                lock_at=3,
                unlock_at=5,
                output_stream=io.StringIO(),
                output_file=str(csv_multi),
            )
            multi_html = visualize_csv_to_html(csv_multi).read_text(encoding="utf-8")

            csv_single = Path(tmpdir) / "single.csv"
            run_demo(
                vehicle_id="VEH-ONE",
                steps=1,
                interval=0.0,
                seed=5,
                lock_at=None,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(csv_single),
            )
            single_html = visualize_csv_to_html(csv_single).read_text(encoding="utf-8")

            multi_script = multi_html.split("<script>", 1)[1].rsplit("</script>", 1)[0]
            single_script = single_html.split("<script>", 1)[1].rsplit("</script>", 1)[0]

            harness = Path(tmpdir) / "verify_playback.js"
            harness.write_text(
                """
const assert = require("assert");
const fs = require("fs");

function runScriptWithDom(scriptCode, rowCount) {
  const elements = {};
  function makeEl(id) {
    const listeners = {};
    const attrs = {};
    const el = {
      id,
      value: "0",
      textContent: "",
      className: "",
      disabled: false,
      children: [],
      set innerHTML(_) { this.children = []; },
      classList: {
        _set: new Set(),
        toggle(name, force) {
          if (force) this._set.add(name);
          else this._set.delete(name);
        },
        contains(name) { return this._set.has(name); }
      },
      appendChild(c) { this.children.push(c); },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      addEventListener(evt, fn) { listeners[evt] = listeners[evt] || []; listeners[evt].push(fn); },
      trigger(evt) { (listeners[evt] || []).forEach(fn => fn()); },
    };
    elements[id] = el;
    return el;
  }

  ["vehicle-select", "card-vehicle-id", "card-route-points", "card-max-speed",
   "card-engine-states", "card-start-time", "card-end-time", "svg-bounds-label",
   "route-polyline", "route-points-layer", "start-marker-circle", "start-marker-label",
   "end-marker-circle", "end-marker-label", "telemetry-tbody",
   "vehicle-marker", "btn-play", "btn-pause", "btn-reset", "speed-select",
   "timeline-slider", "step-counter", "pb-timestamp", "pb-coords", "pb-speed", "pb-engine"]
    .forEach(makeEl);
  elements["speed-select"].value = "1";

  const rows = Array.from({ length: rowCount }, (_, i) => makeEl("row-" + i));
  let intervals = [];
  let nextId = 1;

  function makeNode(tag) {
    const node = makeEl(tag + "-" + Math.random());
    node.children = [];
    node.appendChild = (c) => { node.children.push(c); };
    return node;
  }

  global.document = {
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return rows; },
    createElement(tag) { return makeNode(tag); },
    createElementNS(ns, tag) { return makeNode(tag); },
  };
  global.setInterval = (fn, ms) => {
    const entry = { id: nextId++, fn, ms, cleared: false };
    intervals.push(entry);
    return entry.id;
  };
  global.clearInterval = (id) => {
    const entry = intervals.find(e => e.id === id);
    if (entry) entry.cleared = true;
  };

  eval(scriptCode);
  return { elements, rows, intervals };
}

// 1. Multi-point route checks
const multiCode = fs.readFileSync(process.argv[2], "utf8");
const m = runScriptWithDom(multiCode, 6);
assert.strictEqual(m.elements["step-counter"].textContent, "1 / 6");
assert.strictEqual(m.elements["pb-engine"].textContent, "UNLOCKED");
assert.strictEqual(m.elements["telemetry-tbody"].children[0].classList.contains("active-row"), true);

// Slider to index 2 (step 3, LOCKED)
m.elements["timeline-slider"].value = "2";
m.elements["timeline-slider"].trigger("input");
assert.strictEqual(m.elements["step-counter"].textContent, "3 / 6");
assert.strictEqual(m.elements["pb-engine"].textContent, "LOCKED");
assert.strictEqual(m.elements["pb-speed"].textContent, "0.00 km/h");
assert.strictEqual(m.elements["vehicle-marker"].getAttribute("fill"), "#dc2626");
assert.strictEqual(m.elements["telemetry-tbody"].children[2].classList.contains("active-row"), true);

// Reset
m.elements["btn-reset"].trigger("click");
assert.strictEqual(m.elements["step-counter"].textContent, "1 / 6");
assert.strictEqual(m.elements["timeline-slider"].value, "0");
assert.strictEqual(m.elements["telemetry-tbody"].children[0].classList.contains("active-row"), true);

// Speeds: 0.5x (1600ms), 1x (800ms), 2x (400ms) + Play/Pause synchronization
for (const [spd, expectedMs] of [["0.5", 1600], ["1", 800], ["2", 400]]) {
  m.elements["speed-select"].value = spd;
  m.elements["btn-play"].trigger("click");
  const activeTimer = m.intervals[m.intervals.length - 1];
  assert.strictEqual(activeTimer.ms, expectedMs);
  assert.strictEqual(activeTimer.cleared, false);
  activeTimer.fn();
  m.elements["btn-pause"].trigger("click");
  assert.strictEqual(activeTimer.cleared, true);
}
assert.strictEqual(m.elements["step-counter"].textContent, "4 / 6");
assert.strictEqual(m.elements["telemetry-tbody"].children[3].classList.contains("active-row"), true);

// 2. Single-point route checks
const singleCode = fs.readFileSync(process.argv[3], "utf8");
const s = runScriptWithDom(singleCode, 1);
assert.strictEqual(s.elements["step-counter"].textContent, "1 / 1");
assert.strictEqual(s.elements["timeline-slider"].disabled, true);
s.elements["btn-play"].trigger("click");
s.elements["btn-pause"].trigger("click");
s.elements["btn-reset"].trigger("click");
assert.strictEqual(s.elements["step-counter"].textContent, "1 / 1");
""",
                encoding="utf-8",
            )
            multi_js_path = Path(tmpdir) / "multi.js"
            single_js_path = Path(tmpdir) / "single.js"
            multi_js_path.write_text(multi_script, encoding="utf-8")
            single_js_path.write_text(single_script, encoding="utf-8")

            proc = subprocess.run(
                [node_bin, str(harness), str(multi_js_path), str(single_js_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node playback harness failed:\n{proc.stderr}")

    def test_vehicle_grouping_and_fleet_switching(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fleet_csv = Path(tmpdir) / "fleet.csv"
            run_demo(
                vehicle_id="VEH-A",
                steps=4,
                interval=0.0,
                seed=10,
                lock_at=3,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(fleet_csv),
            )
            run_demo(
                vehicle_id="VEH-B",
                steps=2,
                interval=0.0,
                seed=20,
                lock_at=None,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(fleet_csv),
            )
            run_demo(
                vehicle_id="VEH-C",
                steps=1,
                interval=0.0,
                seed=30,
                lock_at=1,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(fleet_csv),
            )

            snapshots = read_telemetry_csv(fleet_csv)
            grouped = group_snapshots_by_vehicle(snapshots)
            self.assertEqual(list(grouped.keys()), ["VEH-A", "VEH-B", "VEH-C"])
            self.assertEqual([len(grouped[k]) for k in grouped], [4, 2, 1])

            html_path = visualize_csv_to_html(fleet_csv)
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn('id="vehicle-select"', html_text)
            self.assertIn("3 vehicle(s) in recording", html_text)
            self.assertIn("VEH-A (4 pts)", html_text)
            self.assertIn("VEH-B (2 pts)", html_text)
            self.assertIn("VEH-C (1 pts)", html_text)

            node_bin = shutil.which("node")
            if node_bin is None:
                self.skipTest("Node.js not available in environment")

            fleet_script = html_text.split("<script>", 1)[1].rsplit("</script>", 1)[0]
            script_file = Path(tmpdir) / "fleet.js"
            script_file.write_text(fleet_script, encoding="utf-8")
            harness = Path(tmpdir) / "verify_fleet.js"
            harness.write_text(
                """
const assert = require("assert");
const fs = require("fs");

const elements = {};
function makeEl(id) {
  const listeners = {};
  const attrs = {};
  const el = {
    id,
    value: "0",
    textContent: "",
    className: "",
    disabled: false,
    children: [],
    set innerHTML(_) { this.children = []; },
    classList: {
      _set: new Set(),
      toggle(name, force) { if (force) this._set.add(name); else this._set.delete(name); },
      contains(name) { return this._set.has(name); }
    },
    appendChild(c) { this.children.push(c); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    addEventListener(evt, fn) { listeners[evt] = listeners[evt] || []; listeners[evt].push(fn); },
    trigger(evt) { (listeners[evt] || []).forEach(fn => fn()); },
  };
  elements[id] = el;
  return el;
}

["vehicle-select", "card-vehicle-id", "card-route-points", "card-max-speed",
 "card-engine-states", "card-start-time", "card-end-time", "svg-bounds-label",
 "route-polyline", "route-points-layer", "start-marker-circle", "start-marker-label",
 "end-marker-circle", "end-marker-label", "telemetry-tbody",
 "vehicle-marker", "btn-play", "btn-pause", "btn-reset", "speed-select",
 "timeline-slider", "step-counter", "pb-timestamp", "pb-coords", "pb-speed", "pb-engine"]
  .forEach(makeEl);
elements["speed-select"].value = "1";

const intervals = [];
let nextId = 1;
global.document = {
  getElementById(id) { return elements[id] || null; },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl(tag + "-" + Math.random()); },
  createElementNS(ns, tag) { return makeEl(tag + "-" + Math.random()); },
};
global.setInterval = (fn, ms) => {
  const entry = { id: nextId++, fn, ms, cleared: false };
  intervals.push(entry);
  return entry.id;
};
global.clearInterval = (id) => {
  const entry = intervals.find(e => e.id === id);
  if (entry) entry.cleared = true;
};

eval(fs.readFileSync(process.argv[2], "utf8"));

// Initial vehicle is VEH-A (4 pts)
assert.strictEqual(elements["card-vehicle-id"].textContent, "VEH-A");
assert.strictEqual(elements["step-counter"].textContent, "1 / 4");

// Start playback and advance to step 2 on VEH-A
elements["btn-play"].trigger("click");
const timerA = intervals[intervals.length - 1];
timerA.fn();
assert.strictEqual(elements["step-counter"].textContent, "2 / 4");

// Switch to VEH-B: must stop active playback and reset to 1 / 2
elements["vehicle-select"].value = "VEH-B";
elements["vehicle-select"].trigger("change");
assert.strictEqual(timerA.cleared, true);
assert.strictEqual(elements["card-vehicle-id"].textContent, "VEH-B");
assert.strictEqual(elements["step-counter"].textContent, "1 / 2");
assert.strictEqual(elements["timeline-slider"].disabled, false);
assert.strictEqual(elements["telemetry-tbody"].children.length, 2);

// Switch to VEH-C (1 pt, LOCKED): must reset to 1 / 1 and disable slider
elements["vehicle-select"].value = "VEH-C";
elements["vehicle-select"].trigger("change");
assert.strictEqual(elements["card-vehicle-id"].textContent, "VEH-C");
assert.strictEqual(elements["step-counter"].textContent, "1 / 1");
assert.strictEqual(elements["timeline-slider"].disabled, true);
assert.strictEqual(elements["pb-engine"].textContent, "LOCKED");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(harness), str(script_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node fleet harness failed:\n{proc.stderr}")

    def test_reproducible_fleet_demo_does_not_duplicate_on_repeated_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "fleet.csv"
            html_path = Path(tmpdir) / "fleet.html"

            out_csv_1, out_html_1 = run_fleet_demo(csv_path=str(csv_path), html_path=str(html_path))
            self.assertTrue(out_csv_1.exists())
            self.assertTrue(out_html_1.exists())
            first_snaps = read_telemetry_csv(out_csv_1)
            self.assertEqual(len(first_snaps), 19)  # 8 + 6 + 5

            # Second run on same path must overwrite/reset cleanly, not duplicate rows
            out_csv_2, out_html_2 = run_fleet_demo(csv_path=str(csv_path), html_path=str(html_path))
            second_snaps = read_telemetry_csv(out_csv_2)
            self.assertEqual(len(second_snaps), 19)
            grouped = group_snapshots_by_vehicle(second_snaps)
            self.assertEqual(list(grouped.keys()), ["VEH-001", "VEH-002", "VEH-003"])
            self.assertEqual([len(grouped[k]) for k in grouped], [8, 6, 5])
            self.assertIn("3 vehicle(s) in recording", out_html_2.read_text(encoding="utf-8"))

    def test_fleet_demo_rejects_unrelated_files_unless_overwrite_and_preserves_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Existing unrelated CSV is rejected and preserved; HTML is not created
            unrelated_csv = Path(tmpdir) / "notes.csv"
            unrelated_html = Path(tmpdir) / "notes.html"
            unrelated_csv.write_text("col_a,col_b\n1,2\n", encoding="utf-8")

            with self.assertRaises(TelemetryWriteError) as csv_ctx:
                run_fleet_demo(csv_path=str(unrelated_csv), html_path=str(unrelated_html))
            self.assertIn("--overwrite", str(csv_ctx.exception))
            self.assertEqual(unrelated_csv.read_text(encoding="utf-8"), "col_a,col_b\n1,2\n")
            self.assertFalse(unrelated_html.exists())

            # 2. Existing generated CSV + unrelated HTML -> rejected BEFORE touching CSV!
            demo_csv = Path(tmpdir) / "fleet.csv"
            custom_unrelated_html = Path(tmpdir) / "page.html"
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(Path(tmpdir) / "fleet.html"))
            original_demo_csv = demo_csv.read_text(encoding="utf-8")
            custom_unrelated_html.write_text("<html><body>User Page</body></html>", encoding="utf-8")

            with self.assertRaises(TelemetryWriteError) as html_ctx:
                run_fleet_demo(csv_path=str(demo_csv), html_path=str(custom_unrelated_html))
            self.assertIn("--overwrite", str(html_ctx.exception))
            self.assertEqual(demo_csv.read_text(encoding="utf-8"), original_demo_csv)
            self.assertEqual(
                custom_unrelated_html.read_text(encoding="utf-8"),
                "<html><body>User Page</body></html>",
            )

            # 3. Same CSV and HTML path rejected even with overwrite=True
            with self.assertRaises(TelemetryWriteError):
                run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_csv), overwrite=True)
            self.assertEqual(demo_csv.read_text(encoding="utf-8"), original_demo_csv)

            # 4. Explicit overwrite=True replaces both unrelated CSV and unrelated HTML
            out_csv, out_html = run_fleet_demo(
                csv_path=str(unrelated_csv),
                html_path=str(custom_unrelated_html),
                overwrite=True,
            )
            self.assertEqual(len(read_telemetry_csv(out_csv)), 19)
            self.assertIn("Offline Vehicle Route &amp; Playback Dashboard", out_html.read_text(encoding="utf-8"))

    def test_unrelated_veh001_003_csv_and_manually_modified_demo_files_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Unrelated CSV that happens to have valid headers and VEH-001, VEH-002, VEH-003
            tricky_csv = Path(tmpdir) / "tricky_fleet.csv"
            tricky_html = Path(tmpdir) / "tricky_fleet.html"
            tricky_csv.write_text(
                ",".join(CSVTelemetryWriter.HEADERS)
                + "\n"
                + "VEH-001,2026-12-20T14:00:00+00:00,12.970000,77.590000,10.00,UNLOCKED\n"
                + "VEH-002,2026-12-20T14:00:01+00:00,12.970100,77.590100,20.00,UNLOCKED\n"
                + "VEH-003,2026-12-20T14:00:02+00:00,12.970200,77.590200,0.00,LOCKED\n",
                encoding="utf-8",
            )
            tricky_original = tricky_csv.read_text(encoding="utf-8")

            with self.assertRaises(TelemetryWriteError) as tricky_ctx:
                run_fleet_demo(csv_path=str(tricky_csv), html_path=str(tricky_html))
            self.assertIn("--overwrite", str(tricky_ctx.exception))
            self.assertEqual(tricky_csv.read_text(encoding="utf-8"), tricky_original)
            self.assertFalse(tricky_html.exists())

            # 2. Generate legitimate demo files, then manually modify the CSV
            demo_csv = Path(tmpdir) / "demo.csv"
            demo_html = Path(tmpdir) / "demo.html"
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))
            # Unmodified repeated run succeeds
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))

            modified_csv_text = demo_csv.read_text(encoding="utf-8") + "VEH-001,2026-12-20T15:00:00+00:00,12.97,77.59,15.00,UNLOCKED\n"
            demo_csv.write_text(modified_csv_text, encoding="utf-8")
            original_html_text = demo_html.read_text(encoding="utf-8")

            with self.assertRaises(TelemetryWriteError):
                run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))
            self.assertEqual(demo_csv.read_text(encoding="utf-8"), modified_csv_text)
            self.assertEqual(demo_html.read_text(encoding="utf-8"), original_html_text)

            # 3. Restore demo cleanly with overwrite=True, then manually modify the HTML
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html), overwrite=True)
            unmodified_csv_text = demo_csv.read_text(encoding="utf-8")
            modified_html_text = demo_html.read_text(encoding="utf-8") + "<!-- manual edit -->\n"
            demo_html.write_text(modified_html_text, encoding="utf-8")

            with self.assertRaises(TelemetryWriteError):
                run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))
            self.assertEqual(demo_csv.read_text(encoding="utf-8"), unmodified_csv_text)
            self.assertEqual(demo_html.read_text(encoding="utf-8"), modified_html_text)

    def test_manifest_path_collisions_and_failed_generation_preserve_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            demo_csv = base_dir / "fleet.csv"
            demo_html = base_dir / "fleet.html"
            manifest_path = base_dir / ".telematics_demo_manifest.json"

            # Generate initial valid demo + manifest
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))
            orig_csv = demo_csv.read_text(encoding="utf-8")
            orig_html = demo_html.read_text(encoding="utf-8")
            orig_manifest = manifest_path.read_text(encoding="utf-8")

            # 1. CSV or HTML pointing directly to manifest (and relative equivalent) must fail
            prev_cwd = os.getcwd()
            try:
                os.chdir(base_dir)
                with self.assertRaises(TelemetryWriteError) as csv_man_ctx:
                    run_fleet_demo(
                        csv_path="./.telematics_demo_manifest.json",
                        html_path=str(demo_html),
                        overwrite=True,
                    )
                self.assertIn("must not overwrite manifest", str(csv_man_ctx.exception))

                with self.assertRaises(TelemetryWriteError) as html_man_ctx:
                    run_fleet_demo(
                        csv_path=str(demo_csv),
                        html_path="./.telematics_demo_manifest.json",
                        overwrite=True,
                    )
                self.assertIn("must not overwrite manifest", str(html_man_ctx.exception))
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)
            self.assertEqual(demo_csv.read_text(encoding="utf-8"), orig_csv)

            # 2. Symlink and hard-link aliases to manifest must fail
            sym_alias = base_dir / "manifest_symlink.html"
            try:
                os.symlink(manifest_path, sym_alias)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(demo_csv), html_path=str(sym_alias), overwrite=True)
                self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)

            hard_alias = base_dir / "manifest_hardlink.html"
            try:
                os.link(manifest_path, hard_alias)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(demo_csv), html_path=str(hard_alias), overwrite=True)
                self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)

            # 3. Failed mid-run generation must preserve existing CSV, HTML, and manifest
            with mock.patch("telematics.main.visualize_csv_to_html", side_effect=TelemetryWriteError("boom")):
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))

            self.assertEqual(demo_csv.read_text(encoding="utf-8"), orig_csv)
            self.assertEqual(demo_html.read_text(encoding="utf-8"), orig_html)
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)

    def test_rollback_restores_all_files_on_html_and_manifest_write_failures(self) -> None:
        from telematics import main as telematics_main

        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            demo_csv = base_dir / "fleet.csv"
            demo_html = base_dir / "fleet.html"
            manifest_path = base_dir / ".telematics_demo_manifest.json"

            # Seed initial outputs and record their exact original contents
            run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html))
            orig_csv = demo_csv.read_text(encoding="utf-8")
            orig_html = demo_html.read_text(encoding="utf-8")
            orig_manifest = manifest_path.read_text(encoding="utf-8")

            # Mutate target_csv marker in staged check by running with overwrite=True and
            # simulating failure on the 2nd _replace_file call (HTML replacement)
            real_replace = telematics_main._replace_file

            def fail_on_html(src: Path, dst: Path) -> None:
                if dst == demo_html:
                    raise OSError("simulated HTML replacement failure")
                real_replace(src, dst)

            with mock.patch("telematics.main._replace_file", side_effect=fail_on_html):
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html), overwrite=True)

            self.assertEqual(demo_csv.read_text(encoding="utf-8"), orig_csv)
            self.assertEqual(demo_html.read_text(encoding="utf-8"), orig_html)
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)

            # Simulate failure on the 3rd _replace_file call (manifest replacement)
            def fail_on_manifest(src: Path, dst: Path) -> None:
                if dst == manifest_path:
                    raise OSError("simulated manifest replacement failure")
                real_replace(src, dst)

            with mock.patch("telematics.main._replace_file", side_effect=fail_on_manifest):
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(demo_csv), html_path=str(demo_html), overwrite=True)

            self.assertEqual(demo_csv.read_text(encoding="utf-8"), orig_csv)
            self.assertEqual(demo_html.read_text(encoding="utf-8"), orig_html)
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), orig_manifest)

            # Fresh target (no pre-existing files): failure on HTML must remove partial CSV
            fresh_csv = base_dir / "fresh.csv"
            fresh_html = base_dir / "fresh.html"

            def fail_on_fresh_html(src: Path, dst: Path) -> None:
                if dst == fresh_html:
                    raise OSError("simulated fresh HTML failure")
                real_replace(src, dst)

            with mock.patch("telematics.main._replace_file", side_effect=fail_on_fresh_html):
                with self.assertRaises(TelemetryWriteError):
                    run_fleet_demo(csv_path=str(fresh_csv), html_path=str(fresh_html))

            self.assertFalse(fresh_csv.exists())
            self.assertFalse(fresh_html.exists())


class TestMonitoringAndAlerts(unittest.TestCase):
    """Tests for local JSON telemetry ingestion, alert rules, and multi-vehicle tracking."""

    def test_ingest_valid_and_invalid_json_payloads(self) -> None:
        raw_json = json.dumps(
            {
                "vehicle_id": "VEH-ESP-1",
                "timestamp": "2026-12-20T15:30:00Z",
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 45.0,
                "ignition_state": "LOCKED",
            }
        )
        snap = ingest_telemetry_json(raw_json)
        self.assertEqual(snap.record.vehicle_id, "VEH-ESP-1")
        self.assertEqual(snap.engine_state, EngineState.LOCKED)

        for bad_payload in (
            "{bad json",
            "[1, 2, 3]",
            {"vehicle_id": "VEH-1", "timestamp": "2026-12-20T15:30:00Z", "latitude": 999.0, "longitude": 77.0, "speed_kmh": 10.0},
            {"vehicle_id": "VEH-1", "timestamp": "bad-ts", "latitude": 12.0, "longitude": 77.0, "speed_kmh": 10.0},
            {"vehicle_id": "VEH-1", "timestamp": "2026-12-20T15:30:00Z", "latitude": 12.0, "longitude": 77.0, "speed_kmh": 10.0, "ignition_state": "BROKEN"},
            {"vehicle_id": "VEH-1", "timestamp": "2026-12-20T15:30:00Z", "latitude": 12.0, "longitude": 77.0, "speed_kmh": 10.0, "ignition_state": 123},
        ):
            with self.subTest(bad_payload=bad_payload):
                with self.assertRaises(ValidationError):
                    ingest_telemetry_json(bad_payload)  # type: ignore[arg-type]

    def test_overspeed_stale_and_movement_while_locked_alerts(self) -> None:
        base_time = datetime(2026, 12, 20, 15, 30, 0, tzinfo=timezone.utc)
        monitor = VehicleMonitor(
            config=AlertConfig(overspeed_kmh=60.0, stale_after_seconds=10.0)
        )

        # 1. Overspeed alert
        _, alerts_1 = monitor.ingest(
            {
                "vehicle_id": "VEH-A",
                "timestamp": base_time.isoformat(),
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 75.0,
                "ignition_state": "UNLOCKED",
            },
            now=base_time + timedelta(seconds=2),
        )
        self.assertEqual([a.alert_type for a in alerts_1], [AlertType.OVERSPEED])

        # 2. Movement while LOCKED (via speed > 0)
        _, alerts_2 = monitor.ingest(
            {
                "vehicle_id": "VEH-A",
                "timestamp": (base_time + timedelta(seconds=3)).isoformat(),
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 12.0,
                "ignition_state": "LOCKED",
            },
            now=base_time + timedelta(seconds=4),
        )
        self.assertEqual([a.alert_type for a in alerts_2], [AlertType.MOVEMENT_WHILE_LOCKED])

        # 3. Movement while LOCKED (via coordinate shift even with speed == 0)
        _, alerts_3 = monitor.ingest(
            {
                "vehicle_id": "VEH-A",
                "timestamp": (base_time + timedelta(seconds=5)).isoformat(),
                "latitude": 12.9750,
                "longitude": 77.5980,
                "speed_kmh": 0.0,
                "ignition_state": "LOCKED",
            },
            now=base_time + timedelta(seconds=6),
        )
        self.assertEqual([a.alert_type for a in alerts_3], [AlertType.MOVEMENT_WHILE_LOCKED])

        # 4. Stationary while LOCKED clears movement alert
        _, alerts_4 = monitor.ingest(
            {
                "vehicle_id": "VEH-A",
                "timestamp": (base_time + timedelta(seconds=7)).isoformat(),
                "latitude": 12.9750,
                "longitude": 77.5980,
                "speed_kmh": 0.0,
                "ignition_state": "LOCKED",
            },
            now=base_time + timedelta(seconds=8),
        )
        self.assertEqual(alerts_4, [])

        # 5. Stale telemetry detected via check_stale
        stale_map = monitor.check_stale(now=base_time + timedelta(seconds=30))
        self.assertEqual([a.alert_type for a in stale_map["VEH-A"]], [AlertType.STALE_TELEMETRY])

    def test_multiple_vehicles_tracked_independently_and_dashboard_csv_preserved(self) -> None:
        base_time = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)
        monitor = VehicleMonitor(
            config=AlertConfig(overspeed_kmh=50.0, stale_after_seconds=15.0),
            clock=lambda: base_time,
        )

        monitor.ingest(
            {
                "vehicle_id": "VEH-1",
                "timestamp": base_time.isoformat(),
                "latitude": 12.97,
                "longitude": 77.59,
                "speed_kmh": 90.0,
                "ignition_state": "UNLOCKED",
            },
            now=base_time,
        )
        monitor.ingest(
            {
                "vehicle_id": "VEH-2",
                "timestamp": base_time.isoformat(),
                "latitude": 13.00,
                "longitude": 77.60,
                "speed_kmh": 30.0,
                "ignition_state": "UNLOCKED",
            },
            now=base_time,
        )

        self.assertEqual(set(monitor.all_latest().keys()), {"VEH-1", "VEH-2"})
        self.assertEqual([a.alert_type for a in monitor.alerts_for("VEH-1")], [AlertType.OVERSPEED])
        self.assertEqual(monitor.alerts_for("VEH-2"), [])

        # Verify dashboard displays alerts and CSV export is preserved
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "alerts_demo.csv"
            buf = io.StringIO()
            display = run_demo(
                vehicle_id="VEH-ALERT",
                steps=3,
                interval=0.0,
                seed=42,
                lock_at=None,
                unlock_at=None,
                output_stream=buf,
                output_file=str(csv_path),
                alert_config=AlertConfig(overspeed_kmh=10.0),
            )
            rendered = display.render()
            self.assertIn("ACTIVE ALERTS", rendered)
            self.assertIn("OVERSPEED", rendered)
            self.assertEqual(len(read_telemetry_csv(csv_path)), 3)

    def test_controllable_clock_stale_updates_clearing_and_independent_timeouts(self) -> None:
        t0 = datetime(2026, 12, 20, 17, 0, 0, tzinfo=timezone.utc)
        clock_state = {"now": t0}
        monitor = VehicleMonitor(
            config=AlertConfig(overspeed_kmh=80.0, stale_after_seconds=10.0),
            clock=lambda: clock_state["now"],
        )

        # Both vehicles report at t0
        monitor.ingest(
            {
                "vehicle_id": "VEH-1",
                "timestamp": t0.isoformat(),
                "latitude": 12.97,
                "longitude": 77.59,
                "speed_kmh": 30.0,
                "ignition_state": "UNLOCKED",
            }
        )
        monitor.ingest(
            {
                "vehicle_id": "VEH-2",
                "timestamp": t0.isoformat(),
                "latitude": 13.00,
                "longitude": 77.60,
                "speed_kmh": 25.0,
                "ignition_state": "UNLOCKED",
            }
        )
        self.assertEqual(monitor.alerts_for("VEH-1"), [])
        self.assertEqual(monitor.alerts_for("VEH-2"), [])

        # At t0 + 6s: VEH-2 reports fresh reading; VEH-1 is silent (6s <= 10s, not stale yet)
        clock_state["now"] = t0 + timedelta(seconds=6)
        monitor.ingest(
            {
                "vehicle_id": "VEH-2",
                "timestamp": clock_state["now"].isoformat(),
                "latitude": 13.01,
                "longitude": 77.61,
                "speed_kmh": 28.0,
                "ignition_state": "UNLOCKED",
            }
        )
        self.assertEqual(monitor.alerts_for("VEH-1"), [])
        self.assertEqual(monitor.alerts_for("VEH-2"), [])

        # At t0 + 12s: telemetry stopped for both; VEH-1 is stale (12s > 10s), VEH-2 is NOT (6s <= 10s)
        clock_state["now"] = t0 + timedelta(seconds=12)
        all_alerts = monitor.all_alerts()
        self.assertEqual([a.alert_type for a in all_alerts["VEH-1"]], [AlertType.STALE_TELEMETRY])
        self.assertEqual(all_alerts["VEH-2"], [])

        # At t0 + 15s: VEH-1 sends a fresh reading -> VEH-1 stale alert clears immediately
        clock_state["now"] = t0 + timedelta(seconds=15)
        _, veh1_alerts = monitor.ingest(
            {
                "vehicle_id": "VEH-1",
                "timestamp": clock_state["now"].isoformat(),
                "latitude": 12.98,
                "longitude": 77.60,
                "speed_kmh": 35.0,
                "ignition_state": "UNLOCKED",
            }
        )
        self.assertEqual(veh1_alerts, [])
        self.assertEqual(monitor.alerts_for("VEH-1"), [])
        self.assertEqual(monitor.alerts_for("VEH-2"), [])  # 15 - 6 = 9s <= 10s

        # At t0 + 17s: VEH-2 has now timed out (17 - 6 = 11s > 10s) while VEH-1 stays clear (2s <= 10s)
        clock_state["now"] = t0 + timedelta(seconds=17)
        self.assertEqual(monitor.alerts_for("VEH-1"), [])
        self.assertEqual([a.alert_type for a in monitor.alerts_for("VEH-2")], [AlertType.STALE_TELEMETRY])

    def test_stale_alert_demo_pauses_refreshes_triggers_and_clears(self) -> None:
        buf = io.StringIO()
        display, monitor = run_stale_demo(
            vehicle_id="VEH-STALE",
            stale_after_seconds=5.0,
            active_steps=2,
            pause_ticks=7,
            resume_steps=2,
            interval=0.0,
            seed=42,
            output_stream=buf,
        )
        output = buf.getvalue()
        self.assertEqual(output.count("VEHICLE TELEMATICS DASHBOARD"), 11)
        self.assertEqual(display.total_updates, 4)  # 2 active + 2 resumed (none during 7 pause ticks)

        # Split into individual rendered frames
        frames = [
            "VEHICLE TELEMATICS DASHBOARD" + chunk
            for chunk in output.split("VEHICLE TELEMATICS DASHBOARD")[1:]
        ]
        self.assertEqual(len(frames), 11)

        # Frames 0..6 (2 active + first 5 pause ticks up to 5.0s): no stale alert yet
        for idx in range(7):
            self.assertNotIn("STALE_TELEMETRY", frames[idx])

        # Frames 7..8 (6.0s and 7.0s pause > 5.0s): STALE_TELEMETRY shown on dashboard
        self.assertIn("[VEH-STALE] STALE_TELEMETRY", frames[7])
        self.assertIn("6.0s > 5.0s", frames[7])
        self.assertIn("[VEH-STALE] STALE_TELEMETRY", frames[8])
        self.assertIn("7.0s > 5.0s", frames[8])

        # Frames 9..10 (resumed telemetry): STALE_TELEMETRY cleared
        self.assertNotIn("STALE_TELEMETRY", frames[9])
        self.assertNotIn("STALE_TELEMETRY", frames[10])
        self.assertEqual(monitor.alerts_for("VEH-STALE"), [])


class TestOfflineNMEAParsing(unittest.TestCase):
    """Tests for offline GPS NMEA-0183 parsing, error handling, and monitoring integration."""

    def test_parse_valid_rmc_north_east_and_south_west(self) -> None:
        body_ne = "GPRMC,153000.00,A,1258.2960,N,07735.6760,E,18.5,045.0,201226,,,A"
        s_ne = f"${body_ne}*{compute_nmea_checksum(body_ne)}"
        rec_ne = parse_rmc_to_telemetry(s_ne, vehicle_id="VEH-N1", ignition_state=EngineState.UNLOCKED)
        self.assertEqual(rec_ne["vehicle_id"], "VEH-N1")
        self.assertEqual(rec_ne["timestamp"], "2026-12-20T15:30:00+00:00")
        self.assertAlmostEqual(rec_ne["latitude"], 12.9716, places=4)
        self.assertAlmostEqual(rec_ne["longitude"], 77.5946, places=4)
        self.assertAlmostEqual(rec_ne["speed_kmh"], round(18.5 * 1.852, 2))
        self.assertEqual(rec_ne["ignition_state"], "UNLOCKED")

        body_sw = "GNRMC,081530.50,A,3352.0000,S,15112.0000,W,0.0,000.0,201226,,,A"
        s_sw = f"${body_sw}*{compute_nmea_checksum(body_sw)}"
        rec_sw = parse_rmc_to_telemetry(s_sw, vehicle_id="VEH-N2", ignition_state=EngineState.LOCKED)
        self.assertAlmostEqual(rec_sw["latitude"], -33.866667, places=5)
        self.assertAlmostEqual(rec_sw["longitude"], -151.2, places=5)
        self.assertEqual(rec_sw["speed_kmh"], 0.0)
        self.assertEqual(rec_sw["ignition_state"], "LOCKED")

    def test_invalid_checksum_missing_fix_and_malformed_sentences_rejected(self) -> None:
        # Invalid checksum
        with self.assertRaises(NMEAChecksumError):
            parse_rmc_to_telemetry("$GPRMC,153000.00,A,1258.2960,N,07735.6760,E,18.5,045.0,201226,,,A*FF")

        # Missing fix (status V)
        void_body = "GPRMC,153000.00,V,,,,,0.0,,201226,,,N"
        with self.assertRaises(NMEAMissingFixError):
            parse_rmc_to_telemetry(f"${void_body}*{compute_nmea_checksum(void_body)}")

        # Malformed sentences
        bad_bodies = [
            "GPGGA,153000.00,1258.2960,N,07735.6760,E,1,08,0.9,900.0,M,,",  # unsupported type
            "GPRMC,153000.00,A,1299.9999,N,07735.6760,E,18.5,045.0,201226,,,A",  # minutes >= 60
            "GPRMC,999999.00,A,1258.2960,N,07735.6760,E,18.5,045.0,201226,,,A",  # invalid time
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                with self.assertRaises(NMEAParseError):
                    parse_rmc_to_telemetry(f"${body}*{compute_nmea_checksum(body)}")

        with self.assertRaises(NMEAParseError):
            parse_rmc_to_telemetry("GPRMC,no_dollar*00")
        with self.assertRaises(NMEAParseError):
            parse_rmc_to_telemetry("$GPRMC,no_checksum")

    def test_sample_nmea_fixture_feeds_monitoring_and_csv_pipeline(self) -> None:
        fixture_path = Path(__file__).resolve().parent.parent / "data" / "sample_nmea.nmea"
        self.assertTrue(fixture_path.exists())

        with tempfile.TemporaryDirectory() as tmpdir:
            out_csv = Path(tmpdir) / "nmea_out.csv"
            buf = io.StringIO()
            display, monitor = run_nmea_demo(
                nmea_file=str(fixture_path),
                vehicle_id="VEH-FIXTURE",
                output_file=str(out_csv),
                alert_config=AlertConfig(overspeed_kmh=80.0),
                output_stream=buf,
            )
            self.assertEqual(display.total_updates, 4)
            # Step 3 in fixture is 48.0 knots = 88.90 km/h (> 80.0), cleared on step 4 (12.5 knots)
            self.assertIn("[VEH-FIXTURE] OVERSPEED", buf.getvalue())
            last_ts = datetime(2026, 12, 20, 15, 30, 15, tzinfo=timezone.utc)
            self.assertEqual(monitor.alerts_for("VEH-FIXTURE", now=last_ts), [])
            self.assertEqual(len(read_telemetry_csv(out_csv)), 4)

            # skip_invalid=True skips bad lines while preserving valid ones
            mixed_file = Path(tmpdir) / "mixed.nmea"
            void_body = "GPRMC,153000.00,V,,,,,0.0,,201226,,,N"
            valid_body = "GPRMC,153000.00,A,1258.2960,N,07735.6760,E,10.0,045.0,201226,,,A"
            mixed_file.write_text(
                f"${void_body}*{compute_nmea_checksum(void_body)}\n"
                "bad line without checksum\n"
                f"${valid_body}*{compute_nmea_checksum(valid_body)}\n",
                encoding="utf-8",
            )
            with self.assertRaises(NMEAMissingFixError):
                load_nmea_file(mixed_file, skip_invalid=False)
            parsed = load_nmea_file(mixed_file, vehicle_id="VEH-MIX", skip_invalid=True)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["vehicle_id"], "VEH-MIX")

    def test_step5_speed_gauge_alert_banner_and_vehicle_monitor_integration(self) -> None:
        base_time = datetime(2026, 12, 20, 19, 0, 0, tzinfo=timezone.utc)
        monitor = VehicleMonitor(config=AlertConfig(overspeed_kmh=50.0, stale_after_seconds=30.0))

        # VEH-FAST has an overspeed alert at its latest reading
        s1, _ = monitor.ingest(
            {
                "vehicle_id": "VEH-FAST",
                "timestamp": base_time.isoformat(),
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 72.0,
                "ignition_state": "UNLOCKED",
            },
            now=base_time,
        )
        # VEH-LOCKED is stationary and LOCKED with no alerts
        s2, _ = monitor.ingest(
            {
                "vehicle_id": "VEH-LOCKED",
                "timestamp": (base_time + timedelta(seconds=1)).isoformat(),
                "latitude": 13.0100,
                "longitude": 77.6100,
                "speed_kmh": 0.0,
                "ignition_state": "LOCKED",
            },
            now=base_time + timedelta(seconds=1),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            html_path = Path(tmpdir) / "step5_dashboard.html"
            from telematics.visualizer import generate_route_html

            html_text = generate_route_html([s1, s2], monitor=monitor)
            html_path.write_text(html_text, encoding="utf-8")

            # Verify speed gauge, alert banner, per-vehicle latest table, and fleet playback preserved
            self.assertIn('id="speed-gauge"', html_text)
            self.assertIn('id="gauge-speed-value"', html_text)
            self.assertIn('id="gauge-fill"', html_text)
            self.assertIn('id="alert-banner"', html_text)
            self.assertIn('id="fleet-latest-table"', html_text)
            self.assertIn("LOCKED (Simulated)", html_text)
            self.assertIn("UNLOCKED (Simulated)", html_text)
            self.assertIn("[OVERSPEED]", html_text)
            self.assertIn('id="vehicle-select"', html_text)
            self.assertIn('id="btn-play"', html_text)
            self.assertIn('id="geo-map"', html_text)
            self.assertIn('id="svg-fallback"', html_text)

            node_bin = shutil.which("node")
            if node_bin is None:
                self.skipTest("Node.js not available in environment")

            script_code = html_text.split("<script>", 1)[1].rsplit("</script>", 1)[0]
            script_file = Path(tmpdir) / "step5.js"
            script_file.write_text(script_code, encoding="utf-8")
            harness = Path(tmpdir) / "verify_step5.js"
            harness.write_text(
                """
const assert = require("assert");
const fs = require("fs");

const elements = {};
function makeEl(id) {
  const listeners = {};
  const attrs = {};
  const el = {
    id,
    value: "0",
    textContent: "",
    className: "",
    disabled: false,
    style: {},
    children: [],
    set innerHTML(_) { this.children = []; },
    classList: {
      _set: new Set(),
      toggle(name, force) { if (force) this._set.add(name); else this._set.delete(name); },
      contains(name) { return this._set.has(name); }
    },
    appendChild(c) { this.children.push(c); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    addEventListener(evt, fn) { listeners[evt] = listeners[evt] || []; listeners[evt].push(fn); },
    trigger(evt) { (listeners[evt] || []).forEach(fn => fn()); },
  };
  elements[id] = el;
  return el;
}

["vehicle-select", "card-vehicle-id", "card-route-points", "card-max-speed",
 "card-engine-states", "card-start-time", "card-end-time", "svg-bounds-label",
 "route-polyline", "route-points-layer", "start-marker-circle", "start-marker-label",
 "end-marker-circle", "end-marker-label", "telemetry-tbody",
 "alert-banner", "gauge-speed-value", "gauge-fill",
 "vehicle-marker", "btn-play", "btn-pause", "btn-reset", "speed-select",
 "timeline-slider", "step-counter", "pb-timestamp", "pb-coords", "pb-speed", "pb-engine"]
  .forEach(makeEl);
elements["speed-select"].value = "1";

global.document = {
  getElementById(id) { return elements[id] || null; },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl(tag + "-" + Math.random()); },
  createElementNS(ns, tag) { return makeEl(tag + "-" + Math.random()); },
};
global.setInterval = () => 1;
global.clearInterval = () => {};

eval(fs.readFileSync(process.argv[2], "utf8"));

// Initial vehicle VEH-FAST: overspeed banner + red gauge (72.00 km/h > 50.0)
assert.strictEqual(elements["card-vehicle-id"].textContent, "VEH-FAST");
assert.ok(elements["alert-banner"].textContent.includes("[OVERSPEED]"));
assert.strictEqual(elements["alert-banner"].className, "alert-banner alert-active");
assert.strictEqual(elements["gauge-speed-value"].textContent, "72.00 km/h");
assert.strictEqual(elements["gauge-fill"].style.backgroundColor, "#dc2626");

// Switch to VEH-LOCKED: clear alert banner, 0.00 km/h gauge, LOCKED simulated state
elements["vehicle-select"].value = "VEH-LOCKED";
elements["vehicle-select"].trigger("change");
assert.strictEqual(elements["card-vehicle-id"].textContent, "VEH-LOCKED");
assert.strictEqual(elements["alert-banner"].className, "alert-banner alert-clear");
assert.ok(elements["alert-banner"].textContent.includes("No active alerts for VEH-LOCKED"));
assert.strictEqual(elements["gauge-speed-value"].textContent, "0.00 km/h");
assert.strictEqual(elements["gauge-fill"].style.width, "0.0%");
assert.strictEqual(elements["pb-engine"].textContent, "LOCKED");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(harness), str(script_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node Step 5 harness failed:\n{proc.stderr}")

    def test_historical_report_labeled_offline_playback_and_shows_alert_eval_time(self) -> None:
        from telematics.visualizer import generate_route_html

        historical_ts = datetime(2022, 5, 10, 8, 15, 30, tzinfo=timezone.utc)
        rec = parse_and_validate_gps(
            {
                "vehicle_id": "VEH-HIST-2022",
                "timestamp": historical_ts.isoformat(),
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 40.0,
            }
        )
        snap = TelemetrySnapshot(record=rec, engine_state=EngineState.UNLOCKED)
        html_text = generate_route_html([snap])

        self.assertIn("Offline Vehicle Route &amp; Playback Dashboard", html_text)
        self.assertIn("Offline Playback of Recorded/Simulated Telemetry (Not Live Tracking", html_text)
        self.assertIn("Playback Speed Gauge (Offline Simulated)", html_text)
        self.assertNotIn("Live Speed Gauge", html_text)
        self.assertIn("evaluated at 2022-05-10 08:15:30 UTC", html_text)
        # Historical report evaluated at its own endpoint must not falsely trigger STALE_TELEMETRY
        self.assertNotIn("STALE_TELEMETRY", html_text)

    def test_geofence_inside_boundary_outside_and_return_to_zone(self) -> None:
        center_lat, center_lon = 12.9716, 77.5946
        default_geo = GeofenceConfig(center_lat=center_lat, center_lon=center_lon)
        self.assertEqual(default_geo.radius_m, 200.0)
        self.assertAlmostEqual(haversine_distance_m(center_lat, center_lon, center_lat, center_lon), 0.0)

        with self.assertRaises(ValueError):
            GeofenceConfig(center_lat=95.0, center_lon=77.0)
        with self.assertRaises(ValueError):
            GeofenceConfig(center_lat=12.0, center_lon=77.0, radius_m=0.0)

        # Compute exact latitude offsets for ~199.5 m (inside boundary) and ~200.5 m (outside boundary)
        meters_per_deg_lat = haversine_distance_m(center_lat, center_lon, center_lat + 1.0, center_lon)
        inside_boundary_lat = center_lat + (199.5 / meters_per_deg_lat)
        outside_boundary_lat = center_lat + (200.5 / meters_per_deg_lat)
        far_outside_lat = center_lat + (500.0 / meters_per_deg_lat)

        t0 = datetime(2026, 12, 20, 20, 0, 0, tzinfo=timezone.utc)
        monitor = VehicleMonitor(config=AlertConfig(default_geofence=default_geo))

        # 1. Inside (at centre)
        _, a1 = monitor.ingest(
            {
                "vehicle_id": "VEH-GEO",
                "timestamp": t0.isoformat(),
                "latitude": center_lat,
                "longitude": center_lon,
                "speed_kmh": 20.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0,
        )
        self.assertEqual(a1, [])

        # 2. Just inside boundary (~199.5m <= 200m)
        _, a2 = monitor.ingest(
            {
                "vehicle_id": "VEH-GEO",
                "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                "latitude": inside_boundary_lat,
                "longitude": center_lon,
                "speed_kmh": 20.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0 + timedelta(seconds=2),
        )
        self.assertEqual(a2, [])

        # 3. Just outside boundary (~200.5m > 200m) -> GEOFENCE_EXIT
        _, a3 = monitor.ingest(
            {
                "vehicle_id": "VEH-GEO",
                "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                "latitude": outside_boundary_lat,
                "longitude": center_lon,
                "speed_kmh": 20.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0 + timedelta(seconds=4),
        )
        self.assertEqual([a.alert_type for a in a3], [AlertType.GEOFENCE_EXIT])

        # 4. Far outside (~500m) -> GEOFENCE_EXIT persists
        _, a4 = monitor.ingest(
            {
                "vehicle_id": "VEH-GEO",
                "timestamp": (t0 + timedelta(seconds=6)).isoformat(),
                "latitude": far_outside_lat,
                "longitude": center_lon,
                "speed_kmh": 25.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0 + timedelta(seconds=6),
        )
        self.assertEqual([a.alert_type for a in a4], [AlertType.GEOFENCE_EXIT])

        # 5. Return to zone -> GEOFENCE_EXIT clears
        _, a5 = monitor.ingest(
            {
                "vehicle_id": "VEH-GEO",
                "timestamp": (t0 + timedelta(seconds=8)).isoformat(),
                "latitude": center_lat + (50.0 / meters_per_deg_lat),
                "longitude": center_lon,
                "speed_kmh": 15.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0 + timedelta(seconds=8),
        )
        self.assertEqual(a5, [])

    def test_independent_geofences_per_vehicle_and_dashboard_display(self) -> None:
        lat1, lon1 = 12.9716, 77.5946
        lat2, lon2 = 13.0500, 77.6500
        m_per_deg = haversine_distance_m(lat1, lon1, lat1 + 1.0, lon1)

        monitor = VehicleMonitor(
            config=AlertConfig(
                geofences_by_vehicle={
                    "VEH-G1": GeofenceConfig(center_lat=lat1, center_lon=lon1, radius_m=200.0),
                    "VEH-G2": GeofenceConfig(center_lat=lat2, center_lon=lon2, radius_m=500.0),
                }
            )
        )

        t0 = datetime(2026, 12, 20, 20, 10, 0, tzinfo=timezone.utc)
        # VEH-G1 is 350m away (> 200m) -> GEOFENCE_EXIT
        s1, a1 = monitor.ingest(
            {
                "vehicle_id": "VEH-G1",
                "timestamp": t0.isoformat(),
                "latitude": lat1 + (350.0 / m_per_deg),
                "longitude": lon1,
                "speed_kmh": 25.0,
                "ignition_state": "UNLOCKED",
            },
            now=t0,
        )
        # VEH-G2 is 350m away from its own centre (<= 500m) -> inside, no alert
        s2, a2 = monitor.ingest(
            {
                "vehicle_id": "VEH-G2",
                "timestamp": t0.isoformat(),
                "latitude": lat2 + (350.0 / m_per_deg),
                "longitude": lon2,
                "speed_kmh": 0.0,
                "ignition_state": "LOCKED",
            },
            now=t0,
        )

        self.assertEqual([a.alert_type for a in a1], [AlertType.GEOFENCE_EXIT])
        self.assertEqual(a2, [])

        # Verify console dashboard and offline HTML playback both display GEOFENCE_EXIT
        display = LocalTelemetryDisplay()
        display.record(s1)
        display.record(s2)
        display.set_alerts(monitor.all_alerts(now=t0))
        console_out = display.render()
        self.assertIn("[VEH-G1] GEOFENCE_EXIT", console_out)
        self.assertNotIn("[VEH-G2] GEOFENCE_EXIT", console_out)

        from telematics.visualizer import generate_route_html

        html_out = generate_route_html([s1, s2], monitor=monitor)
        self.assertIn("[GEOFENCE_EXIT]", html_out)
        self.assertIn("LOCKED (Simulated)", html_out)
        self.assertIn('id="btn-play"', html_out)

    def test_changing_geofence_radius_reevaluates_latest_reading(self) -> None:
        center_lat, center_lon = 12.9716, 77.5946
        m_per_deg = haversine_distance_m(center_lat, center_lon, center_lat + 1.0, center_lon)
        t0 = datetime(2026, 12, 20, 20, 20, 0, tzinfo=timezone.utc)

        monitor = VehicleMonitor(
            config=AlertConfig(
                default_geofence=GeofenceConfig(center_lat=center_lat, center_lon=center_lon, radius_m=200.0)
            ),
            clock=lambda: t0,
        )

        # Vehicle is 150m away: inside 200m geofence
        _, initial_alerts = monitor.ingest(
            {
                "vehicle_id": "VEH-DYN",
                "timestamp": t0.isoformat(),
                "latitude": center_lat + (150.0 / m_per_deg),
                "longitude": center_lon,
                "speed_kmh": 20.0,
                "ignition_state": "UNLOCKED",
            }
        )
        self.assertEqual(initial_alerts, [])

        # Tighten radius to 100m -> GEOFENCE_EXIT activates immediately on latest reading
        tight_alerts = monitor.set_geofence(
            "VEH-DYN",
            GeofenceConfig(center_lat=center_lat, center_lon=center_lon, radius_m=100.0),
        )
        self.assertEqual([a.alert_type for a in tight_alerts], [AlertType.GEOFENCE_EXIT])
        self.assertEqual([a.alert_type for a in monitor.alerts_for("VEH-DYN")], [AlertType.GEOFENCE_EXIT])

        # Expand radius to 250m -> GEOFENCE_EXIT clears immediately on latest reading
        wide_alerts = monitor.set_geofence(
            "VEH-DYN",
            GeofenceConfig(center_lat=center_lat, center_lon=center_lon, radius_m=250.0),
        )
        self.assertEqual(wide_alerts, [])
        self.assertEqual(monitor.alerts_for("VEH-DYN"), [])


class TestRouteHistoryAndAnalytics(unittest.TestCase):
    """Tests for storage adapters, InfluxDB v2 adapter, route analytics, and Grafana JSON."""

    def _make_snapshot(
        self,
        vehicle_id: str,
        ts: datetime,
        lat: float,
        lon: float,
        speed_kmh: float,
        state: EngineState = EngineState.UNLOCKED,
    ) -> TelemetrySnapshot:
        rec = parse_and_validate_gps(
            {
                "vehicle_id": vehicle_id,
                "timestamp": ts.isoformat(),
                "latitude": lat,
                "longitude": lon,
                "speed_kmh": speed_kmh,
            }
        )
        return TelemetrySnapshot(record=rec, engine_state=state)

    def test_in_memory_adapter_query_and_time_weighted_analytics(self) -> None:
        t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
        m_per_deg = haversine_distance_m(12.9716, 77.5946, 13.9716, 77.5946)

        # Uneven intervals: 0s->10s (moving 36 km/h -> 54 km/h), 10s->30s (idle 0 km/h -> 0 km/h)
        s1 = self._make_snapshot("VEH-1", t0, 12.9716, 77.5946, 36.0, EngineState.UNLOCKED)
        s2 = self._make_snapshot(
            "VEH-1",
            t0 + timedelta(seconds=10),
            12.9716 + (125.0 / m_per_deg),
            77.5946,
            54.0,
            EngineState.UNLOCKED,
        )
        s3 = self._make_snapshot(
            "VEH-1",
            t0 + timedelta(seconds=30),
            12.9716 + (125.0 / m_per_deg),
            77.5946,
            0.0,
            EngineState.LOCKED,
        )
        # Second vehicle and out-of-range reading should be excluded by query
        s_other = self._make_snapshot("VEH-2", t0 + timedelta(seconds=5), 13.0, 77.6, 50.0)
        s_late = self._make_snapshot("VEH-1", t0 + timedelta(seconds=120), 12.98, 77.60, 20.0)

        adapter = InMemoryTelemetryAdapter()
        for snap in (s3, s_other, s1, s_late, s2):
            adapter.write_snapshot(snap)

        history, metrics = query_and_analyze_route(
            adapter,
            vehicle_id="VEH-1",
            start_utc=t0,
            end_utc=t0 + timedelta(seconds=40),
            idle_speed_threshold_kmh=1.0,
        )
        self.assertEqual(len(history), 3)
        self.assertEqual(metrics.point_count, 3)
        self.assertEqual(metrics.duration_seconds, 30.0)
        self.assertAlmostEqual(metrics.total_distance_m, 125.0, delta=0.5)
        # Weighted avg speed: ((36+54)/2 * 10 + (54+0)/2 * 20) / 30 = (450 + 540)/30 = 33.0
        self.assertAlmostEqual(metrics.time_weighted_avg_speed_kmh, 33.0, places=2)
        # s2->s3 has prev speed 54.0 (not idle); add a 4th idle->idle segment to verify idle_time
        s4 = self._make_snapshot(
            "VEH-1",
            t0 + timedelta(seconds=40),
            12.9716 + (125.0 / m_per_deg),
            77.5946,
            0.0,
            EngineState.LOCKED,
        )
        adapter.write_snapshot(s4)
        _, metrics2 = query_and_analyze_route(
            adapter,
            vehicle_id="VEH-1",
            start_utc=t0,
            end_utc=t0 + timedelta(seconds=40),
            idle_speed_threshold_kmh=1.0,
        )
        self.assertEqual(metrics2.idle_time_seconds, 10.0)

    def test_csv_adapter_on_local_fixture_preserves_csv_and_playback(self) -> None:
        demo_csv = Path(__file__).resolve().parent.parent / "data" / "demo_telemetry.csv"
        adapter = CSVTelemetryAdapter(demo_csv)
        history, metrics = query_and_analyze_route(
            adapter,
            vehicle_id="VEH-001",
            start_utc=datetime(2020, 1, 1, tzinfo=timezone.utc),
            end_utc=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )
        expected_rows = [s for s in read_telemetry_csv(demo_csv) if s.record.vehicle_id == "VEH-001"]
        self.assertEqual(len(history), len(expected_rows))
        self.assertGreaterEqual(len(history), 12)
        self.assertGreater(metrics.total_distance_m, 0.0)
        self.assertGreater(metrics.idle_time_seconds, 0.0)

        from telematics.visualizer import generate_route_html

        self.assertIn("Offline Vehicle Route &amp; Playback Dashboard", generate_route_html(history))

    def test_influxdb_v2_adapter_simulated_transport_and_grafana_json(self) -> None:
        captured_requests = []

        def fake_request(req, timeout):
            captured_requests.append((req.full_url, req.get_method(), req.data.decode("utf-8"), timeout))
            if req.full_url.endswith("/api/v2/write?org=test-org&bucket=telematics&precision=ns"):
                return b""
            return (
                b"#datatype,string,long,dateTime:RFC3339,string,double,double,double,string\n"
                b",result,table,_time,vehicle_id,latitude,longitude,speed_kmh,engine_state\n"
                b",,0,2026-12-20T10:00:00Z,VEH-INF,12.971600,77.594600,36.00,UNLOCKED\n"
                b",,0,2026-12-20T10:00:10Z,VEH-INF,12.972500,77.594600,0.00,LOCKED\n"
            )

        influx = InfluxDBTelemetryAdapter(
            url="http://localhost:8086",
            org="test-org",
            bucket="telematics",
            token="test-token",
            request_fn=fake_request,
        )
        self.assertIn("InfluxDB 2.x", influx.SUPPORTED_VERSION)

        t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
        snap = self._make_snapshot("VEH-INF", t0, 12.9716, 77.5946, 36.0, EngineState.UNLOCKED)
        influx.write_snapshot(snap)
        self.assertIn("vehicle_telemetry,vehicle_id=VEH-INF", captured_requests[0][2])

        rows = influx.query_history("VEH-INF", t0, t0 + timedelta(seconds=20))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].engine_state, EngineState.LOCKED)

        # Network/transport error raises StorageAdapterError
        def failing_request(req, timeout):
            raise OSError("connection refused")

        failing_influx = InfluxDBTelemetryAdapter(
            url="http://localhost:8086",
            org="test-org",
            bucket="telematics",
            token="test-token",
            request_fn=failing_request,
        )
        with self.assertRaises(StorageAdapterError):
            failing_influx.write_snapshot(snap)

        # Verify Grafana Geomap dashboard JSON exists and contains geomap + InfluxDB Flux panels
        grafana_path = (
            Path(__file__).resolve().parent.parent / "dashboards" / "grafana_geomap_dashboard.json"
        )
        dashboard = json.loads(grafana_path.read_text(encoding="utf-8"))
        panel_types = [p["type"] for p in dashboard["panels"]]
        self.assertIn("geomap", panel_types)
        self.assertIn("timeseries", panel_types)
        self.assertIn("stat", panel_types)

    def test_analytics_long_gaps_duplicate_timestamps_and_single_point(self) -> None:
        t0 = datetime(2026, 12, 20, 11, 0, 0, tzinfo=timezone.utc)
        m_per_deg = haversine_distance_m(12.9716, 77.5946, 13.9716, 77.5946)

        # 1. Single-point route -> time-weighted avg speed is None (unavailable)
        single = [self._make_snapshot("VEH-S", t0, 12.9716, 77.5946, 42.0)]
        single_metrics = compute_route_analytics(single)
        self.assertEqual(single_metrics.duration_seconds, 0.0)
        self.assertEqual(single_metrics.total_distance_m, 0.0)
        self.assertEqual(single_metrics.idle_time_seconds, 0.0)
        self.assertIsNone(single_metrics.time_weighted_avg_speed_kmh)

        # 2. Duplicate timestamps (two points at t0 with different coords -> 0 distance/duration, None speed)
        dup_only = [
            self._make_snapshot("VEH-D", t0, 12.9716, 77.5946, 20.0),
            self._make_snapshot("VEH-D", t0, 12.9800, 77.6000, 40.0),
        ]
        dup_metrics = compute_route_analytics(dup_only)
        self.assertEqual(dup_metrics.duration_seconds, 0.0)
        self.assertEqual(dup_metrics.total_distance_m, 0.0)
        self.assertEqual(dup_metrics.idle_time_seconds, 0.0)
        self.assertIsNone(dup_metrics.time_weighted_avg_speed_kmh)

        # 2b. Only long gaps exceeding max_interval_seconds -> 0 duration, None speed
        gap_only = [
            self._make_snapshot("VEH-GAP", t0, 12.9716, 77.5946, 30.0),
            self._make_snapshot("VEH-GAP", t0 + timedelta(seconds=500), 12.9800, 77.6000, 50.0),
        ]
        gap_metrics = compute_route_analytics(gap_only, max_interval_seconds=60.0)
        self.assertEqual(gap_metrics.excluded_gap_count, 1)
        self.assertEqual(gap_metrics.duration_seconds, 0.0)
        self.assertIsNone(gap_metrics.time_weighted_avg_speed_kmh)

        # 3. Normal intervals + 1 long gap (> 60s) + 1 duplicate timestamp
        p1 = self._make_snapshot("VEH-G", t0, 12.9716, 77.5946, 36.0)
        p2 = self._make_snapshot(
            "VEH-G",
            t0 + timedelta(seconds=10),
            12.9716 + (100.0 / m_per_deg),
            77.5946,
            36.0,
        )
        # Duplicate timestamp at +10s (ignored)
        p2_dup = self._make_snapshot(
            "VEH-G",
            t0 + timedelta(seconds=10),
            12.9716 + (500.0 / m_per_deg),
            77.5946,
            99.0,
        )
        # Long gap of 600s (> max_interval_seconds=60.0) jumping 5000m away at 0 km/h
        p3 = self._make_snapshot(
            "VEH-G",
            t0 + timedelta(seconds=610),
            12.9716 + (5000.0 / m_per_deg),
            77.5946,
            0.0,
            EngineState.LOCKED,
        )
        # Normal 10s idle interval after gap
        p4 = self._make_snapshot(
            "VEH-G",
            t0 + timedelta(seconds=620),
            12.9716 + (5000.0 / m_per_deg),
            77.5946,
            0.0,
            EngineState.LOCKED,
        )

        metrics = compute_route_analytics(
            [p1, p2, p2_dup, p3, p4],
            idle_speed_threshold_kmh=1.0,
            max_interval_seconds=60.0,
        )
        self.assertEqual(metrics.excluded_gap_count, 1)
        self.assertEqual(metrics.duration_seconds, 20.0)  # 10s (p1->p2) + 10s (p3->p4)
        self.assertAlmostEqual(metrics.total_distance_m, 100.0, delta=0.5)
        self.assertEqual(metrics.idle_time_seconds, 10.0)  # only p3->p4
        self.assertAlmostEqual(metrics.time_weighted_avg_speed_kmh, 18.0, places=2)  # (36*10 + 0*10)/20


class TestSimulatedNotifications(unittest.TestCase):
    """Tests for local simulated alert notifications, deduplication, and recurrence."""

    def test_formatter_covers_all_alert_types(self) -> None:
        from telematics.monitoring import AlertEvent

        t0 = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        for alert_type in (
            AlertType.OVERSPEED,
            AlertType.STALE_TELEMETRY,
            AlertType.MOVEMENT_WHILE_LOCKED,
            AlertType.GEOFENCE_EXIT,
        ):
            event = AlertEvent(
                vehicle_id="VEH-FMT",
                alert_type=alert_type,
                message="test message",
                timestamp=t0,
            )
            subject, body = format_alert_notification(event)
            self.assertIn("VEH-FMT", subject)
            self.assertIn("2026-12-20 21:00:00 UTC", body)
            self.assertIn("test message", body)

    def test_deduplication_recurrence_and_multi_vehicle_isolation(self) -> None:
        t0 = datetime(2026, 12, 20, 21, 10, 0, tzinfo=timezone.utc)
        clock_state = {"now": t0}
        monitor = VehicleMonitor(
            config=AlertConfig(overspeed_kmh=50.0, stale_after_seconds=30.0),
            clock=lambda: clock_state["now"],
        )
        notifier = SimulatedNotifier()

        def send(vid: str, offset_s: int, speed: float) -> None:
            clock_state["now"] = t0 + timedelta(seconds=offset_s)
            monitor.ingest(
                {
                    "vehicle_id": vid,
                    "timestamp": clock_state["now"].isoformat(),
                    "latitude": 12.9716,
                    "longitude": 77.5946,
                    "speed_kmh": speed,
                    "ignition_state": "UNLOCKED",
                }
            )
            notifier.process_alerts(monitor.all_alerts())

        # Ongoing OVERSPEED on VEH-1 across 3 steps -> only 1 notification emitted
        send("VEH-1", 0, 70.0)
        send("VEH-1", 1, 75.0)
        send("VEH-1", 2, 80.0)
        self.assertEqual(len(notifier.history), 1)
        self.assertEqual(notifier.history[0].status, "SIMULATED_DELIVERED")

        # VEH-2 triggers OVERSPEED independently -> 2nd total notification
        send("VEH-2", 3, 65.0)
        self.assertEqual(len(notifier.history), 2)
        self.assertEqual(notifier.history[1].vehicle_id, "VEH-2")

        # Clear VEH-1 OVERSPEED, then recur -> 3rd total notification
        send("VEH-1", 4, 30.0)
        self.assertEqual(len(notifier.history), 2)
        send("VEH-1", 5, 90.0)
        self.assertEqual(len(notifier.history), 3)
        self.assertEqual(notifier.history[2].vehicle_id, "VEH-1")
        self.assertEqual(notifier.history[2].alert_type, AlertType.OVERSPEED)

    def test_console_dashboard_displays_deduplicated_notification_history(self) -> None:
        buf = io.StringIO()
        run_stale_demo(
            vehicle_id="VEH-NOTIF",
            stale_after_seconds=5.0,
            active_steps=2,
            pause_ticks=7,
            resume_steps=2,
            interval=0.0,
            seed=42,
            output_stream=buf,
        )
        output = buf.getvalue()
        self.assertIn("NOTIFICATION HISTORY (SIMULATED LOCAL - 1 total)", output)
        self.assertIn("SIMULATED_DELIVERED (local_sim): [VEH-NOTIF] Telemetry Timeout Alert", output)


class TestLocalAcceptanceSuite(unittest.TestCase):
    """Tests for Step 10 local acceptance suite and pass/fail report generation."""

    def test_synchronized_error_metrics_and_zero_speed_handling(self) -> None:
        t0 = datetime(2026, 12, 20, 21, 30, 0, tzinfo=timezone.utc)
        m_per_deg = haversine_distance_m(12.9716, 77.5946, 13.9716, 77.5946)

        def snap(ts, lat, lon, spd):
            return TelemetrySnapshot(
                record=parse_and_validate_gps(
                    {
                        "vehicle_id": "VEH-REF",
                        "timestamp": ts.isoformat(),
                        "latitude": lat,
                        "longitude": lon,
                        "speed_kmh": spd,
                    }
                ),
                engine_state=EngineState.UNLOCKED,
            )

        ref = [
            snap(t0, 12.9716, 77.5946, 0.0),
            snap(t0 + timedelta(seconds=5), 12.9720, 77.5950, 40.0),
        ]
        obs = [
            snap(t0, 12.9716 + (2.0 / m_per_deg), 77.5946, 0.5),
            snap(t0 + timedelta(seconds=5), 12.9720 + (10.0 / m_per_deg), 77.5950, 41.0),
        ]

        metrics = evaluate_synchronized_samples(
            obs,
            ref,
            thresholds=AcceptanceThresholds(
                max_position_error_m=5.0,
                max_abs_speed_error_kmh=1.5,
                max_speed_error_pct=5.0,
            ),
        )
        # First sample has reference speed 0.0 -> speed_error_pct must be None, within thresholds -> PASS
        self.assertIsNone(metrics[0].speed_error_pct)
        self.assertAlmostEqual(metrics[0].abs_speed_error_kmh, 0.5, places=2)
        self.assertTrue(metrics[0].passed)

        # Second sample has 10m position error (> 5.0m) -> FAIL
        self.assertAlmostEqual(metrics[1].position_error_m, 10.0, delta=0.2)
        self.assertAlmostEqual(metrics[1].speed_error_pct, 2.5, places=2)
        self.assertFalse(metrics[1].passed)

        # Unsynchronized timestamps must raise ValueError
        with self.assertRaises(ValueError):
            evaluate_synchronized_samples(
                [snap(t0 + timedelta(seconds=1), 12.9716, 77.5946, 0.0)],
                [ref[0]],
            )

        # Mismatched vehicle_id between observed and reference must raise ValueError
        other_vehicle_obs = TelemetrySnapshot(
            record=parse_and_validate_gps(
                {
                    "vehicle_id": "VEH-OTHER",
                    "timestamp": t0.isoformat(),
                    "latitude": 12.9716,
                    "longitude": 77.5946,
                    "speed_kmh": 0.0,
                }
            ),
            engine_state=EngineState.UNLOCKED,
        )
        with self.assertRaises(ValueError):
            evaluate_synchronized_samples([other_vehicle_obs], [ref[0]])

        # Negative, NaN, and Inf thresholds must raise ValueError
        for kwargs in (
            {"max_position_error_m": -1.0},
            {"max_abs_speed_error_kmh": float("nan")},
            {"max_speed_error_pct": float("inf")},
            {"max_position_error_m": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    AcceptanceThresholds(**kwargs)  # type: ignore[arg-type]

    def test_run_local_acceptance_suite_generates_pass_fail_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            report_path = Path(tmpdir) / "acceptance_report.md"
            report = run_local_acceptance_suite(report_path=report_path)
            self.assertTrue(report.overall_passed)
            self.assertEqual(len(report.checks), 5)
            self.assertTrue(all(c.passed for c in report.checks))
            self.assertTrue(report_path.exists())

            md = report_path.read_text(encoding="utf-8")
            self.assertIn("**PASS**", md)
            self.assertIn("N/A (ref=0.0)", md)
            self.assertIn("Geofence Exit & Return-to-Zone", md)
            self.assertIn("Simulated Locked-State Movement", md)
            self.assertIn("Stale Telemetry Detection", md)
            self.assertIn("Notification Deduplication & Recurrence", md)


class TestLiveHTTPServer(unittest.TestCase):
    """Tests for the live HTTP GPS ingestion hub and handler."""

    def test_live_http_hub_and_handler_endpoints(self) -> None:
        from email.message import Message
        from telematics.server import LIVE_DASHBOARD_HTML, LiveTelematicsHub, make_handler

        hub = LiveTelematicsHub(alert_config=AlertConfig(overspeed_kmh=50.0, stale_after_seconds=60.0))
        handler_cls = make_handler(hub)

        def invoke_handler(method: str, path: str, body_dict=None):
            raw_body = json.dumps(body_dict).encode("utf-8") if body_dict is not None else b""
            out_buf = io.BytesIO()
            headers = Message()
            headers["Content-Length"] = str(len(raw_body))

            inst = handler_cls.__new__(handler_cls)
            inst.path = path
            inst.headers = headers
            inst.rfile = io.BytesIO(raw_body)
            inst.wfile = out_buf
            inst.request_version = "HTTP/1.1"
            status_holder = {"code": None}

            def capture_response(code, message=None):
                status_holder["code"] = int(code)

            inst.send_response = capture_response
            inst.send_header = lambda k, v: None
            inst.end_headers = lambda: None

            if method == "GET":
                inst.do_GET()
            else:
                inst.do_POST()
            return status_holder["code"], out_buf.getvalue().decode("utf-8")

        # 1. GET / serves live dashboard HTML
        code, html_body = invoke_handler("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Online GPS Vehicle Monitoring", html_body)
        self.assertEqual(html_body, LIVE_DASHBOARD_HTML)

        # 2. POST /api/telemetry ingests live JSON and triggers OVERSPEED
        now_iso = datetime.now(timezone.utc).isoformat()
        code, resp_text = invoke_handler(
            "POST",
            "/api/telemetry",
            {
                "vehicle_id": "VEH-HTTP",
                "timestamp": now_iso,
                "latitude": 12.9716,
                "longitude": 77.5946,
                "speed_kmh": 75.0,
            },
        )
        self.assertEqual(code, 200)
        resp_json = json.loads(resp_text)
        self.assertEqual(resp_json["vehicle_id"], "VEH-HTTP")
        self.assertEqual(resp_json["alerts"], ["OVERSPEED"])

        # 3. POST /api/nmea ingests NMEA RMC sentence
        nmea_body = "GPRMC,153000.00,A,1258.2960,N,07735.6760,E,18.5,045.0,201226,,,A"
        code, _ = invoke_handler(
            "POST",
            "/api/nmea",
            {"sentence": f"${nmea_body}*{compute_nmea_checksum(nmea_body)}", "vehicle_id": "VEH-NMEA"},
        )
        self.assertEqual(code, 200)

        # 4. POST /api/engine toggles simulated lock state
        code, eng_text = invoke_handler("POST", "/api/engine", {"vehicle_id": "VEH-HTTP", "state": "LOCKED"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(eng_text)["engine_state"], "LOCKED")

        # 5. GET /api/state reflects both vehicles and notifications
        code, state_text = invoke_handler("GET", "/api/state")
        self.assertEqual(code, 200)
        state = json.loads(state_text)
        self.assertIn("VEH-HTTP", state["vehicles"])
        self.assertIn("VEH-NMEA", state["vehicles"])
        self.assertEqual(state["vehicles"]["VEH-HTTP"]["engine_state"], "LOCKED")

        # 6. Invalid telemetry returns HTTP 400
        code, err_text = invoke_handler("POST", "/api/telemetry", {"vehicle_id": "VEH-BAD", "latitude": 999.0})
        self.assertEqual(code, 400)
        self.assertIn("error", json.loads(err_text))

    def test_chh_sambhajinagar_nearby_police_stations_and_city_route(self) -> None:
        from telematics.server import LiveTelematicsHub, find_nearby_police_stations

        # Near Kranti Chowk (19.8742, 75.3372) -> Kranti Chowk Police Station must be closest
        nearby_kranti = find_nearby_police_stations(19.8743, 75.3373, limit=3)
        self.assertEqual(len(nearby_kranti), 3)
        self.assertEqual(nearby_kranti[0]["name"], "Kranti Chowk Police Station")
        self.assertLess(nearby_kranti[0]["distance_m"], 50.0)

        # Near CIDCO N-5 (19.8778, 75.3625) -> CIDCO Police Station must be closest
        nearby_cidco = find_nearby_police_stations(19.8779, 75.3626, limit=3)
        self.assertEqual(nearby_cidco[0]["name"], "CIDCO Police Station")

        # Built-in simulator steps on Chh. Sambhajinagar route and reports nearest_police_station
        hub = LiveTelematicsHub()
        hub.set_simulator_running(True)
        hub.step_simulator()
        state = hub.get_state()
        self.assertEqual(state["city"], "Chhatrapati Sambhajinagar")
        self.assertGreaterEqual(len(state["police_stations"]), 5)
        veh = state["vehicles"]["VEH-SIM-01"]
        self.assertIsNotNone(veh["nearest_police_station"])
        self.assertEqual(veh["nearest_police_station"]["name"], "Kranti Chowk Police Station")

    def test_missing_speed_and_unsupported_sentence_types_rejected(self) -> None:
        # Missing speed field (empty field 7) must raise NMEAParseError, not default to 0.0
        missing_speed_body = "GPRMC,153000.00,A,1258.2960,N,07735.6760,E,,045.0,201226,,,A"
        with self.assertRaises(NMEAParseError) as spd_ctx:
            parse_rmc_to_telemetry(f"${missing_speed_body}*{compute_nmea_checksum(missing_speed_body)}")
        self.assertIn("Missing NMEA speed", str(spd_ctx.exception))

        # Unsupported sentence types (GGA, VTG, GSA) must raise NMEAParseError
        unsupported_bodies = [
            "GPGGA,153000.00,1258.2960,N,07735.6760,E,1,08,0.9,900.0,M,,",
            "GPVTG,045.0,T,,M,18.5,N,34.3,K,A",
            "GPGSA,A,3,04,05,,09,12,,,24,,,,,2.5,1.3,2.1",
        ]
        for body in unsupported_bodies:
            with self.subTest(body=body):
                with self.assertRaises(NMEAParseError):
                    parse_rmc_to_telemetry(f"${body}*{compute_nmea_checksum(body)}")

    def test_stationary_route_renders_without_zero_division(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "stationary.csv"
            run_demo(
                vehicle_id="VEH-STAT",
                steps=3,
                interval=0.0,
                seed=1,
                lock_at=1,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(csv_path),
            )
            html_path = visualize_csv_to_html(csv_path)
            self.assertIn("<svg", html_path.read_text(encoding="utf-8"))

    def test_empty_and_malformed_csv_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = Path(tmpdir) / "missing.csv"
            with self.assertRaises(TelemetryReadError):
                read_telemetry_csv(missing_path)

            empty_path = Path(tmpdir) / "empty.csv"
            empty_path.write_text("", encoding="utf-8")
            with self.assertRaises(TelemetryReadError) as empty_ctx:
                visualize_csv_to_html(empty_path)
            self.assertIn("empty", str(empty_ctx.exception))

            headers_only = Path(tmpdir) / "headers_only.csv"
            headers_only.write_text(",".join(CSVTelemetryWriter.HEADERS) + "\n", encoding="utf-8")
            with self.assertRaises(TelemetryReadError):
                read_telemetry_csv(headers_only)

            bad_cols = Path(tmpdir) / "bad_cols.csv"
            bad_cols.write_text(
                ",".join(CSVTelemetryWriter.HEADERS) + "\nVEH-1,2026-12-20T14:00:00Z,12.9\n",
                encoding="utf-8",
            )
            with self.assertRaises(TelemetryReadError):
                read_telemetry_csv(bad_cols)

            bad_state = Path(tmpdir) / "bad_state.csv"
            bad_state.write_text(
                ",".join(CSVTelemetryWriter.HEADERS)
                + "\nVEH-1,2026-12-20T14:00:00Z,12.97,77.59,25.0,BROKEN\n",
                encoding="utf-8",
            )
            with self.assertRaises(TelemetryReadError):
                read_telemetry_csv(bad_state)

    def test_incompatible_headers_rejected_on_read_and_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_header_csv = Path(tmpdir) / "bad_header.csv"
            bad_header_csv.write_text(
                "id,ts,lat,lon,spd,state\nVEH-1,2026-12-20T14:00:00Z,12.97,77.59,25.0,UNLOCKED\n",
                encoding="utf-8",
            )
            with self.assertRaises(TelemetryReadError) as read_ctx:
                visualize_csv_to_html(bad_header_csv)
            self.assertIn("Invalid CSV headers", str(read_ctx.exception))

            with self.assertRaises(TelemetryWriteError) as write_ctx:
                run_demo(
                    vehicle_id="VEH-1",
                    steps=1,
                    interval=0.0,
                    output_stream=io.StringIO(),
                    output_file=str(bad_header_csv),
                )
            self.assertIn("Incompatible CSV headers", str(write_ctx.exception))

    def test_html_output_cannot_overwrite_input_csv_and_preserves_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "route.csv"
            run_demo(
                vehicle_id="VEH-KEEP",
                steps=2,
                interval=0.0,
                seed=3,
                lock_at=None,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(csv_path),
            )
            original_content = csv_path.read_text(encoding="utf-8")

            # Direct same path
            with self.assertRaises(TelemetryWriteError) as same_ctx:
                visualize_csv_to_html(csv_path, csv_path)
            self.assertIn("must not overwrite input CSV", str(same_ctx.exception))
            self.assertEqual(csv_path.read_text(encoding="utf-8"), original_content)

            # Equivalent relative path vs absolute path
            prev_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                rel_csv = Path("./route.csv")
                abs_html_same = csv_path.resolve()
                with self.assertRaises(TelemetryWriteError) as rel_ctx:
                    visualize_csv_to_html(rel_csv, abs_html_same)
                self.assertIn("must not overwrite input CSV", str(rel_ctx.exception))
                self.assertEqual(csv_path.read_text(encoding="utf-8"), original_content)
            finally:
                os.chdir(prev_cwd)

    def test_hard_link_and_symlink_output_rejected_and_preserve_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "route.csv"
            run_demo(
                vehicle_id="VEH-LINK",
                steps=2,
                interval=0.0,
                seed=8,
                lock_at=None,
                unlock_at=None,
                output_stream=io.StringIO(),
                output_file=str(csv_path),
            )
            original_content = csv_path.read_text(encoding="utf-8")

            hard_link_path = Path(tmpdir) / "route_hardlink.html"
            try:
                os.link(csv_path, hard_link_path)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(TelemetryWriteError) as hl_ctx:
                    visualize_csv_to_html(csv_path, hard_link_path)
                self.assertIn("must not overwrite input CSV", str(hl_ctx.exception))
                self.assertEqual(csv_path.read_text(encoding="utf-8"), original_content)

            symlink_path = Path(tmpdir) / "route_symlink.html"
            try:
                os.symlink(csv_path, symlink_path)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(TelemetryWriteError) as sl_ctx:
                    visualize_csv_to_html(csv_path, symlink_path)
                self.assertIn("must not overwrite input CSV", str(sl_ctx.exception))
                self.assertEqual(csv_path.read_text(encoding="utf-8"), original_content)

    def test_malformed_csv_quoting_and_invalid_utf8_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_quote_csv = Path(tmpdir) / "bad_quote.csv"
            bad_quote_csv.write_text(
                ",".join(CSVTelemetryWriter.HEADERS)
                + '\n"VEH"1,2026-12-20T14:00:00Z,12.97,77.59,25.0,UNLOCKED\n',
                encoding="utf-8",
            )
            with self.assertRaises(TelemetryReadError) as quote_ctx:
                read_telemetry_csv(bad_quote_csv)
            self.assertIn("Malformed CSV formatting", str(quote_ctx.exception))

            bad_utf8_csv = Path(tmpdir) / "bad_utf8.csv"
            bad_utf8_csv.write_bytes(
                b"vehicle_id,timestamp_utc,latitude,longitude,speed_kmh,engine_state\n\xff\xfe\xfd\n"
            )
            with self.assertRaises(TelemetryReadError) as utf8_ctx:
                read_telemetry_csv(bad_utf8_csv)
            self.assertIn("Invalid UTF-8 encoding", str(utf8_ctx.exception))


if __name__ == "__main__":
    unittest.main()
