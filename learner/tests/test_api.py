import json
import threading
import unittest
import urllib.request
from datetime import date, datetime
from http.server import ThreadingHTTPServer

from zoneinfo import ZoneInfo

from homedata_learner.api import App, make_handler
from homedata_learner.store import MemoryStore
from homedata_learner.synth import generate
from homedata_learner.timeutil import UTC

TZ = ZoneInfo("America/Denver")
NOW = datetime(2026, 11, 26, 20, 0, tzinfo=TZ).astimezone(UTC)  # Thanksgiving evening; data runs Oct 1 - Nov 25


def plan_body(**kw):
    body = {"mode": "shadow", "model": {"id": "tsb", "version": "0.1.0"},
            "windows": [{"start": "2026-11-24T06:25:00-07:00", "end": "2026-11-24T07:00:00-07:00",
                         "probability": 0.8}]}
    body.update(kw)
    return json.dumps(body).encode()


class TestApp(unittest.TestCase):
    def setUp(self):
        archive, _ = generate(date(2026, 10, 1), 56, tz=TZ)
        self.store = MemoryStore(archive)
        self.app = App(self.store, tz=TZ, clock=lambda: NOW)

    def test_health(self):
        status, body = self.app.handle("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("tsb", body["models"])
        self.assertTrue(body["data_through"].startswith("2026-11-25T"))

    def test_windows_default_date_is_tomorrow(self):
        status, body = self.app.handle("GET", "/v1/use-cases/recirc/windows")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["date"], "2026-11-27")
        self.assertEqual(body["timezone"], "America/Denver")
        self.assertEqual(body["model"]["id"], "tsb")
        self.assertEqual(body["model"]["trained_through"], "2026-11-26T00:00:00-07:00")  # Nov 25 is the last full day
        self.assertEqual(len(body["slot_probabilities"]), 96)
        self.assertTrue(body["windows"])
        w = body["windows"][0]
        self.assertEqual(set(w), {"start", "end", "probability"})
        self.assertTrue(w["start"].startswith("2026-11-27T") and w["start"].endswith("-07:00"))

    def test_mastra_nightly_run_at_3am(self):
        # Mastra calls at 03:00 local: windows for the same day, score for the day before.
        app = App(self.store, tz=TZ, clock=lambda: datetime(2026, 11, 25, 3, 0, tzinfo=TZ).astimezone(UTC))
        status, body = app.handle("GET", "/v1/use-cases/recirc/windows?date=2026-11-25")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["model"]["trained_through"], "2026-11-25T00:00:00-07:00")  # yesterday is complete
        app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-24", plan_body())
        self.assertEqual(app.handle("POST", "/v1/use-cases/recirc/scores/2026-11-24")[0], 200)

    def test_windows_other_model_and_bad_input(self):
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/recirc/windows?date=2026-11-20&model=last-week")[0], 200)
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/recirc/windows?model=nope")[1]["error"], "unknown_model")
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/recirc/windows?date=11/20")[0], 400)
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/pool/windows")[1]["error"], "unknown_use_case")

    def test_not_ready(self):
        status, body = self.app.handle("GET", "/v1/use-cases/recirc/windows?date=2026-10-05")
        self.assertEqual((status, body["error"], body["needed"]), (404, "not_ready", 7))

    def test_plan_score_roundtrip(self):
        status, plan = self.app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-24", plan_body())
        self.assertEqual(status, 200, plan)
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/recirc/plans/2026-11-24")[1]["windows"],
                         plan["windows"])
        # idempotent: a second PUT replaces it
        self.app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-24", plan_body(windows=[]))
        status, score = self.app.handle("POST", "/v1/use-cases/recirc/scores/2026-11-24")
        self.assertEqual(status, 200, score)
        self.assertEqual((score["windows"], score["hits"], score["mode"]), (0, 0, "shadow"))
        self.assertEqual(score["misses"], score["draws"])
        status, body = self.app.handle("GET", "/v1/use-cases/recirc/scores?from=2026-11-01&to=2026-11-30")
        self.assertEqual([s["date"] for s in body["scores"]], ["2026-11-24"])

    def test_score_errors(self):
        self.assertEqual(self.app.handle("POST", "/v1/use-cases/recirc/scores/2026-11-23")[1]["error"], "no_plan")
        body = plan_body(windows=[{"start": "2026-11-26T06:25:00-07:00", "end": "2026-11-26T07:00:00-07:00"}])
        self.assertEqual(self.app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-27", body)[0], 400)  # wrong day
        body = plan_body(windows=[{"start": "2026-11-27T06:25:00-07:00", "end": "2026-11-27T07:00:00-07:00"}])
        self.assertEqual(self.app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-27", body)[0], 200)
        status, err = self.app.handle("POST", "/v1/use-cases/recirc/scores/2026-11-27")
        self.assertEqual((status, err["error"]), (409, "day_not_finished"))

    def test_plan_validation(self):
        bad = [
            b"not json",
            b"[]",
            plan_body(mode="yolo"),
            plan_body(windows="x"),
            plan_body(windows=[{"start": "2026-11-24T06:25:00", "end": "2026-11-24T07:00:00"}]),  # no offset
            plan_body(windows=[{"start": "2026-11-24T08:00:00-07:00", "end": "2026-11-24T07:00:00-07:00"}]),
            plan_body(windows=[{"start": "2026-11-24T06:00:00-07:00", "end": "2026-11-24T13:00:00-07:00"}]),
            plan_body(windows=[{"start": "2026-11-24T06:00:00-07:00", "end": "2026-11-24T07:00:00-07:00",
                                "probability": 2}]),
            plan_body(windows=[{"start": "2026-11-24T06:00:00-07:00", "end": "2026-11-24T06:05:00-07:00"}] * 97),
            plan_body(model={"x": "y" * 3000}),
        ]
        for b in bad:
            status, body = self.app.handle("PUT", "/v1/use-cases/recirc/plans/2026-11-24", b)
            self.assertEqual(status, 400, (b[:80], body))
        self.assertEqual(self.store.plans, {})

    def test_backtest_endpoint(self):
        status, body = self.app.handle("GET", "/v1/use-cases/recirc/backtest?from=2026-10-01&to=2026-11-25")
        self.assertEqual(status, 200)
        self.assertNotIn("days", body)
        self.assertGreaterEqual(body["totals"]["hit_rate"], 0.5)
        _, body = self.app.handle("GET", "/v1/use-cases/recirc/backtest?from=2026-11-01&to=2026-11-03&days=1")
        self.assertEqual(len(body["days"]), 3)
        self.assertEqual(self.app.handle("GET", "/v1/use-cases/recirc/backtest?from=2024-01-01&to=2026-01-01")[0], 400)

    def test_routing(self):
        self.assertEqual(self.app.handle("GET", "/nope")[0], 404)
        self.assertEqual(self.app.handle("DELETE", "/v1/use-cases/recirc/plans/2026-11-24")[0], 405)
        self.assertEqual(self.app.handle("POST", "/health")[0], 405)

    def test_token(self):
        app = App(self.store, tz=TZ, clock=lambda: NOW, token="s3cret")
        self.assertEqual(app.handle("GET", "/health")[0], 200)  # health stays open for the healthcheck
        self.assertEqual(app.handle("GET", "/v1/use-cases/recirc/windows")[0], 401)
        self.assertEqual(app.handle("GET", "/v1/use-cases/recirc/windows", headers={"Authorization": "Bearer x"})[0], 401)
        self.assertEqual(
            app.handle("GET", "/v1/use-cases/recirc/windows", headers={"authorization": "Bearer s3cret"})[0], 200)

    def test_store_failure_is_500_without_details(self):
        class Broken(MemoryStore):
            def load_archive(self):
                raise RuntimeError("password=hunter2")

            data_through = load_archive

        app = App(Broken(self.store.archive), tz=TZ, clock=lambda: NOW)
        with self.assertLogs("homedata_learner.api", "ERROR"):
            status, body = app.handle("GET", "/health")
        self.assertEqual((status, body["ok"], body["error"]), (503, False, "db_unavailable"))
        self.assertNotIn("hunter2", json.dumps(body))
        with self.assertLogs("homedata_learner.api", "ERROR"):
            self.assertEqual(app.handle("GET", "/v1/use-cases/recirc/windows"), (500, {"error": "internal"}))


class TestHttpServer(unittest.TestCase):
    def test_over_http(self):
        archive, _ = generate(date(2026, 10, 1), 56, tz=TZ)
        app = App(MemoryStore(archive), tz=TZ, clock=lambda: NOW)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urllib.request.urlopen(base + "/health", timeout=10) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "application/json")
                self.assertTrue(json.load(r)["ok"])
            req = urllib.request.Request(base + "/v1/use-cases/recirc/plans/2026-11-24", data=plan_body(),
                                         method="PUT", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(json.load(r)["mode"], "shadow")
            req = urllib.request.Request(base + "/v1/use-cases/recirc/plans/2026-11-24", data=b"x" * 70000,
                                         method="PUT")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(e.exception.code, 413)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
