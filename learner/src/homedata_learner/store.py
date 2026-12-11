"""Where the learner reads the archive and keeps plans and scores. PgStore for real, MemoryStore for tests."""

from __future__ import annotations

import json
from datetime import date
from typing import Protocol

from zoneinfo import ZoneInfo

from .config import Params
from .data import Archive, Draw, mark_cold
from .timeutil import to_utc


class Store(Protocol):
    def load_archive(self) -> Archive: ...
    def get_plan(self, use_case: str, day: date) -> dict | None: ...
    def put_plan(self, use_case: str, day: date, plan: dict) -> None: ...
    def put_score(self, use_case: str, day: date, score: dict) -> None: ...
    def list_scores(self, use_case: str, start: date, end: date) -> list[dict]: ...
    def data_through(self): ...


class MemoryStore:
    def __init__(self, archive: Archive):
        self.archive = archive
        self.plans: dict[tuple[str, date], dict] = {}
        self.scores: dict[tuple[str, date], dict] = {}

    def load_archive(self) -> Archive:
        return self.archive

    def get_plan(self, use_case, day):
        return self.plans.get((use_case, day))

    def put_plan(self, use_case, day, plan):
        self.plans[(use_case, day)] = plan

    def put_score(self, use_case, day, score):
        self.scores[(use_case, day)] = score

    def list_scores(self, use_case, start, end):
        return [s for (u, d), s in sorted(self.scores.items()) if u == use_case and start <= d <= end]

    def data_through(self):
        return self.archive.data_through


NAVIEN_ENTITIES = r"^(sensor|binary_sensor)\.navien_"


class PgStore:
    """Reads features.* and ha.* (via homedata_read); writes only learner.plans and learner.scores."""

    def __init__(self, conninfo: dict, params: Params, tz: ZoneInfo):
        self.conninfo = conninfo
        self.params = params
        self.tz = tz

    def _connect(self):
        import psycopg  # imported here so the pure-Python parts and their tests don't need it

        return psycopg.connect(**self.conninfo)

    def data_through(self):
        """Newest state in the archive. Cheap (hypertable time index), so the healthcheck can call it often."""
        with self._connect() as conn:
            row = conn.execute("SELECT max(time) FROM ha.states_raw").fetchone()
        return to_utc(row[0]) if row and row[0] else None

    def load_archive(self) -> Archive:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT start_time, end_time, coalesce(gallons, 0)::float8 FROM features.draws "
                        "WHERE end_time IS NOT NULL ORDER BY start_time")
            draws = [Draw(to_utc(s), to_utc(e), g) for s, e, g in cur.fetchall()]

            cur.execute(
                "SELECT (s.time AT TIME ZONE %(tz)s)::date AS day, max(s.time) FROM ha.states_raw s "
                "JOIN ha.entities e ON e.id = s.metadata_id WHERE e.entity_id ~ %(re)s GROUP BY 1",
                {"tz": self.tz.key, "re": NAVIEN_ENTITIES})
            per_day = cur.fetchall()
            covered = {d for d, _ in per_day}
            data_through = to_utc(max(t for _, t in per_day)) if per_day else None

            cur.execute("SELECT s.time, e.entity_id, s.state FROM ha.states_raw s "
                        "JOIN ha.entities e ON e.id = s.metadata_id "
                        "WHERE e.entity_id LIKE %s AND s.state IS NOT NULL ORDER BY s.time", ("person.%",))
            presence = [(to_utc(t), who, state == "home") for t, who, state in cur.fetchall()]

            cur.execute("SELECT day, recirc_seconds::float8, burner_seconds::float8, gas_ccf::float8 "
                        "FROM features.daily_hot_water")
            stats = {d: {"recirc_seconds": r, "burner_seconds": b, "gas_ccf": g} for d, r, b, g in cur.fetchall()}

        return Archive(draws=mark_cold(draws, self.params.warm_minutes), covered_days=covered,
                       presence=presence, day_stats=stats, data_through=data_through)

    def get_plan(self, use_case: str, day: date) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT plan FROM learner.plans WHERE use_case = %s AND day = %s",
                               (use_case, day)).fetchone()
        return row[0] if row else None

    def put_plan(self, use_case: str, day: date, plan: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO learner.plans (use_case, day, mode, plan) VALUES (%s, %s, %s, %s::jsonb) "
                "ON CONFLICT (use_case, day) DO UPDATE SET mode = excluded.mode, plan = excluded.plan, "
                "received_at = now()",
                (use_case, day, plan["mode"], json.dumps(plan)))

    def put_score(self, use_case: str, day: date, score: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO learner.scores (use_case, day, mode, score) VALUES (%s, %s, %s, %s::jsonb) "
                "ON CONFLICT (use_case, day) DO UPDATE SET mode = excluded.mode, score = excluded.score, "
                "scored_at = now()",
                (use_case, day, score.get("mode"), json.dumps(score)))

    def list_scores(self, use_case: str, start: date, end: date) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT score FROM learner.scores WHERE use_case = %s AND day BETWEEN %s AND %s "
                                "ORDER BY day", (use_case, start, end)).fetchall()
        return [r[0] for r in rows]


def conninfo_from_env(env: dict) -> dict:
    password_file = env.get("LEARNER_PASSWORD_FILE", "/run/secrets/learner_password")
    with open(password_file, encoding="utf-8") as f:
        password = f.read().strip()
    return {
        "host": env.get("PGHOST", "homedata-timescaledb"),
        "port": int(env.get("PGPORT", "5432")),
        "dbname": env.get("PGDATABASE", "homedata"),
        "user": env.get("PGUSER", "learner"),
        "password": password,
        "connect_timeout": 5,
        "application_name": "homedata-learner",
    }

