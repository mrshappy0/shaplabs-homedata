"""HTTP API for Mastra (contract: docs/learner-api.md). Standard library only: three resources, internal network.

`App.handle` does the work and returns (status, json); the HTTP server around it is thin, so tests call it directly.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from zoneinfo import ZoneInfo

from . import __version__
from .config import Params
from .models import DEFAULT_MODEL, REGISTRY, get_model
from .predict import NotReady, backtest, predict_day
from .scoring import score_day
from .store import Store
from .timeutil import UTC, day_bounds, iso, local_day, to_utc
from .windows import Window

log = logging.getLogger("homedata_learner.api")

USE_CASES = {"recirc"}
MAX_BODY = 64 * 1024
MAX_RANGE_DAYS = 366
MAX_WINDOWS = 96
MAX_WINDOW_HOURS = 6


class HttpError(Exception):
    def __init__(self, status: int, error: str, **extra):
        super().__init__(error)
        self.status, self.body = status, {"error": error, **extra}


def _date(value: str | None, name: str) -> date:
    if not value:
        raise HttpError(400, "bad_request", detail=f"{name} is required (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HttpError(400, "bad_request", detail=f"{name} must be YYYY-MM-DD") from None


def _range(q: dict) -> tuple[date, date]:
    start, end = _date(q.get("from"), "from"), _date(q.get("to"), "to")
    if end < start or (end - start).days >= MAX_RANGE_DAYS:
        raise HttpError(400, "bad_request", detail=f"from..to must be 1..{MAX_RANGE_DAYS} days")
    return start, end


def _ts(value, name: str) -> datetime:
    if not isinstance(value, str):
        raise HttpError(400, "bad_request", detail=f"{name} must be an ISO 8601 string")
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        raise HttpError(400, "bad_request", detail=f"{name} is not ISO 8601") from None
    if ts.tzinfo is None:
        raise HttpError(400, "bad_request", detail=f"{name} needs a UTC offset")
    return to_utc(ts)


class App:
    def __init__(self, store: Store, params: Params | None = None, tz: ZoneInfo | None = None,
                 clock: Callable[[], datetime] | None = None, token: str | None = None):
        self.store = store
        self.params = params or Params()
        self.tz = tz or ZoneInfo("America/Denver")
        self.clock = clock or (lambda: datetime.now(UTC))
        self.token = token or None

    # ------------------------------------------------------------------------------------------------ routing
    ROUTES = [
        ("GET", re.compile(r"^/health$"), "health"),
        ("GET", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/windows$"), "windows"),
        ("GET", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/plans/(\d{4}-\d{2}-\d{2})$"), "get_plan"),
        ("PUT", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/plans/(\d{4}-\d{2}-\d{2})$"), "put_plan"),
        ("POST", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/scores/(\d{4}-\d{2}-\d{2})$"), "post_score"),
        ("GET", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/scores$"), "list_scores"),
        ("GET", re.compile(r"^/v1/use-cases/([a-z0-9-]+)/backtest$"), "backtest"),
    ]

    def handle(self, method: str, target: str, body: bytes = b"", headers: dict | None = None) -> tuple[int, dict]:
        try:
            url = urlsplit(target)
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            path_matched = False
            for m, rx, name in self.ROUTES:
                match = rx.match(url.path)
                if not match:
                    continue
                path_matched = True
                if m != method:
                    continue
                if name != "health":
                    self._auth(headers or {})
                args = list(match.groups())
                if args and name != "health":
                    if args[0] not in USE_CASES:
                        raise HttpError(404, "unknown_use_case", use_case=args[0])
                return getattr(self, name)(*args, q=q, body=body)
            if path_matched:
                raise HttpError(405, "method_not_allowed")
            raise HttpError(404, "not_found")
        except HttpError as e:
            return e.status, e.body
        except Exception:
            log.exception("request failed: %s %s", method, urlsplit(target).path)
            return 500, {"error": "internal"}

    def _auth(self, headers: dict) -> None:
        if not self.token:
            return
        got = {k.lower(): v for k, v in headers.items()}.get("authorization", "")
        if not hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode()):
            raise HttpError(401, "unauthorized")

    # ------------------------------------------------------------------------------------------------ helpers
    def _model(self, q: dict):
        model_id = q.get("model", DEFAULT_MODEL)
        try:
            return get_model(model_id)
        except KeyError:
            raise HttpError(400, "unknown_model", models=sorted(REGISTRY)) from None

    def _model_json(self, model_id: str, trained_through: datetime | None, history_days: int) -> dict:
        return {"id": model_id, "version": __version__,
                "trained_through": iso(trained_through, self.tz) if trained_through else None,
                "history_days": history_days}

    def _finished(self, day: date) -> None:
        if day_bounds(day, self.tz)[1] > self.clock():
            raise HttpError(409, "day_not_finished", date=day.isoformat())

    # ------------------------------------------------------------------------------------------------ endpoints
    def health(self, q: dict, body: bytes):
        try:
            dt = self.store.data_through()
        except Exception:
            log.exception("health: database unavailable")
            return 503, {"ok": False, "error": "db_unavailable", "version": __version__}
        return 200, {"ok": True, "version": __version__, "data_through": iso(dt, self.tz) if dt else None,
                     "models": sorted(REGISTRY), "default_model": DEFAULT_MODEL,
                     "params": self.params.as_dict()}

    def windows(self, use_case: str, q: dict, body: bytes):
        model = self._model(q)
        now = self.clock()
        target = _date(q["date"], "date") if q.get("date") else local_day(now, self.tz) + timedelta(days=1)
        archive = self.store.load_archive()
        try:
            p = predict_day(archive, model, target, now, self.params, self.tz)
        except NotReady as e:
            return 404, {"error": "not_ready", "history_days": e.history_days, "needed": e.needed}
        return 200, {
            "use_case": use_case,
            "date": target.isoformat(),
            "timezone": self.tz.key,
            "model": self._model_json(model.id, p.trained_through(self.tz), len(p.days)),
            "params": self.params.as_dict(),
            "windows": [w.to_json(self.tz) for w in p.windows],
            "slot_minutes": 15,
            "slot_probabilities": [round(x, 3) for x in p.probs],
        }

    def get_plan(self, use_case: str, day_s: str, q: dict, body: bytes):
        plan = self.store.get_plan(use_case, _date(day_s, "date"))
        if plan is None:
            raise HttpError(404, "no_plan", date=day_s)
        return 200, plan

    def put_plan(self, use_case: str, day_s: str, q: dict, body: bytes):
        day = _date(day_s, "date")
        try:
            data = json.loads(body or b"null")
        except ValueError:
            raise HttpError(400, "bad_request", detail="body is not JSON") from None
        if not isinstance(data, dict):
            raise HttpError(400, "bad_request", detail="body must be a JSON object")
        mode = data.get("mode")
        if mode not in ("shadow", "live"):
            raise HttpError(400, "bad_request", detail="mode must be shadow or live")
        model = data.get("model", {})
        if not isinstance(model, dict) or len(json.dumps(model)) > 2048:
            raise HttpError(400, "bad_request", detail="model must be an object (at most 2 KB)")
        windows = data.get("windows")
        if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
            raise HttpError(400, "bad_request", detail=f"windows must be a list of at most {MAX_WINDOWS}")
        lo, hi = day_bounds(day, self.tz)
        norm = []
        for i, w in enumerate(windows):
            if not isinstance(w, dict):
                raise HttpError(400, "bad_request", detail=f"windows[{i}] must be an object")
            s, e = _ts(w.get("start"), f"windows[{i}].start"), _ts(w.get("end"), f"windows[{i}].end")
            if not (s < e and e - s <= timedelta(hours=MAX_WINDOW_HOURS)):
                raise HttpError(400, "bad_request", detail=f"windows[{i}]: need start < end, at most {MAX_WINDOW_HOURS} h")
            if e <= lo - timedelta(hours=1) or s >= hi:
                raise HttpError(400, "bad_request", detail=f"windows[{i}] is not on {day_s}")
            prob = w.get("probability")
            if prob is not None and (isinstance(prob, bool) or not isinstance(prob, (int, float)) or not 0 <= prob <= 1):
                raise HttpError(400, "bad_request", detail=f"windows[{i}].probability must be 0..1")
            norm.append({"start": iso(s, self.tz), "end": iso(e, self.tz),
                         "probability": None if prob is None else round(float(prob), 3)})
        plan = {"use_case": use_case, "date": day.isoformat(), "mode": mode, "model": model, "windows": norm,
                "received_at": iso(self.clock(), self.tz)}
        self.store.put_plan(use_case, day, plan)
        return 200, plan

    def post_score(self, use_case: str, day_s: str, q: dict, body: bytes):
        day = _date(day_s, "date")
        plan = self.store.get_plan(use_case, day)
        if plan is None:
            raise HttpError(404, "no_plan", date=day_s)
        self._finished(day)
        windows = [Window(_ts(w["start"], "start"), _ts(w["end"], "end"), w.get("probability") or 0.0)
                   for w in plan["windows"]]
        result = score_day(day, windows, self.store.load_archive(), self.params, self.tz)
        score = {**result, "use_case": use_case, "mode": plan["mode"], "model": plan.get("model", {}),
                 "scored_at": iso(self.clock(), self.tz)}
        self.store.put_score(use_case, day, score)
        return 200, score

    def list_scores(self, use_case: str, q: dict, body: bytes):
        start, end = _range(q)
        return 200, {"use_case": use_case, "scores": self.store.list_scores(use_case, start, end)}

    def backtest(self, use_case: str, q: dict, body: bytes):
        start, end = _range(q)
        model = self._model(q)
        result = backtest(self.store.load_archive(), model, start, end, self.clock(), self.params, self.tz)
        if q.get("days") != "1":
            result.pop("days")
        return 200, {"use_case": use_case, **result}


# ---------------------------------------------------------------------------------------------------- HTTP
def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "homedata-learner"
        sys_version = ""
        timeout = 30
        protocol_version = "HTTP/1.1"

        def _serve(self, method: str):
            started = time.monotonic()
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > MAX_BODY:
                status, payload = 413, {"error": "body_too_large"}
                self.close_connection = True
            else:
                body = self.rfile.read(length) if length else b""
                status, payload = app.handle(method, self.path, body, dict(self.headers.items()))
            data = json.dumps(payload, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            log.info("%s %s %d %.0fms", method, urlsplit(self.path).path, status, (time.monotonic() - started) * 1000)

        def do_GET(self):
            self._serve("GET")

        def do_PUT(self):
            self._serve("PUT")

        def do_POST(self):
            self._serve("POST")

        def log_message(self, fmt, *args):  # access log is written by _serve, without query strings
            return

    return Handler


def serve(app: App, host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    log.info("listening on %s:%d (version %s)", host, port, __version__)
    server.serve_forever()
