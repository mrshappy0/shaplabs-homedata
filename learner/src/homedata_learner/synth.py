"""A made-up household with a known routine, for tests and the CI backtest. Never written to the real archive.

It produces the same shapes as real data: an Archive for in-memory tests, and SQL rows for the CI database
(the flow sensor and recirculation rows that features.draws is built from, plus person.* presence).
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from .config import Params
from .data import Archive, Draw, mark_cold
from .timeutil import UTC, day_bounds, is_weekend

# (minute of day, spread in minutes, chance per day)
WEEKDAY = [(6 * 60 + 40, 8, 0.9), (7 * 60 + 10, 10, 0.7), (18 * 60 + 45, 20, 0.6), (21 * 60 + 30, 20, 0.4)]
WEEKEND = [(8 * 60 + 30, 25, 0.8), (12 * 60 + 30, 30, 0.4), (19 * 60, 25, 0.6)]
RANDOM_PER_DAY = 1.0  # unpredictable extra uses between 07:00 and 22:00
PEOPLE = ("person.synth_a", "person.synth_b")


@dataclass
class SynthDay:
    day: date
    away: bool  # whole household away: no use at all


def _draws_for_day(rng: random.Random, d: date, tz: ZoneInfo) -> list[tuple[datetime, float, float]]:
    """(start UTC, seconds, gpm) for one day."""
    midnight = datetime(d.year, d.month, d.day, tzinfo=tz)
    out = []
    for minute, spread, chance in WEEKEND if is_weekend(d) else WEEKDAY:
        if rng.random() < chance:
            m = rng.gauss(minute, spread / 2)
            out.append((midnight + timedelta(minutes=m), rng.uniform(60, 480), rng.uniform(1.5, 2.6)))
            if rng.random() < 0.4:  # a follow-up use a few minutes later (warm pipes: not a cold start)
                out.append((midnight + timedelta(minutes=m + rng.uniform(9, 14)), rng.uniform(15, 90), 1.2))
    n = sum(1 for _ in range(4) if rng.random() < RANDOM_PER_DAY / 4)
    for _ in range(n):
        out.append((midnight + timedelta(minutes=rng.uniform(7 * 60, 22 * 60)), rng.uniform(10, 120), 1.0))
    out = [(s.astimezone(UTC), sec, gpm) for s, sec, gpm in out]
    out.sort()
    cleaned: list[tuple[datetime, float, float]] = []
    for s, sec, gpm in out:  # one tap at a time: drop overlaps
        if cleaned and s < cleaned[-1][0] + timedelta(seconds=cleaned[-1][1] + 5):
            continue
        cleaned.append((s, sec, gpm))
    return cleaned


def generate(start: date, days: int, seed: int = 7, tz: ZoneInfo | None = None,
             away_days: tuple[int, ...] = (20, 21, 22)) -> tuple[Archive, list[tuple]]:
    """Returns (archive, rows); rows are (time UTC, entity_id, state, value) for ha.states_raw."""
    tz = tz or ZoneInfo("America/Denver")
    rng = random.Random(seed)
    draws: list[Draw] = []
    rows: list[tuple] = []
    presence: list[tuple[datetime, str, bool]] = []
    covered = set()
    for i in range(days):
        d = start + timedelta(days=i)
        covered.add(d)
        lo, _ = day_bounds(d, tz)
        for h in range(24):  # inlet temperature every hour: proves the day was recorded even with no use
            rows.append((lo + timedelta(hours=h), "sensor.navien_inlet_temp", f"{60 + h % 5}", 60.0 + h % 5))
        away = i in away_days
        midnight = datetime(d.year, d.month, d.day, tzinfo=tz)
        for who in PEOPLE:
            presence.append(((midnight + timedelta(minutes=1)).astimezone(UTC), who, not away))
        if not away and not is_weekend(d):
            leave = (midnight + timedelta(hours=7, minutes=45)).astimezone(UTC)
            back = (midnight + timedelta(hours=17, minutes=30)).astimezone(UTC)
            presence += [(leave, PEOPLE[0], False), (back, PEOPLE[0], True)]
            presence += [(leave, PEOPLE[1], False), (back, PEOPLE[1], True)]
        if away:
            continue
        for s, sec, gpm in _draws_for_day(rng, d, tz):
            e = s + timedelta(seconds=sec)
            draws.append(Draw(s, e, round(gpm * sec / 60, 2)))
            rows.append((s, "sensor.navien_water_flow", f"{gpm:.1f}", round(gpm, 1)))
            rows.append((e, "sensor.navien_water_flow", "0.0", 0.0))
    for t, who, home in presence:
        rows.append((t, who, "home" if home else "not_home", None))
    presence.sort()
    archive = Archive(draws=mark_cold(draws, Params().warm_minutes), covered_days=covered, presence=presence,
                      data_through=max(r[0] for r in rows))
    return archive, rows


def to_sql(rows: list[tuple]) -> str:
    """INSERTs for the CI database (the stand-in Scribe tables in scripts/ci-stack.sh)."""
    ents = sorted({r[1] for r in rows})
    lines = ["INSERT INTO ha.entities (entity_id) VALUES"]
    lines.append(",\n".join(f"  ('{e}')" for e in ents))
    lines.append("ON CONFLICT (entity_id) DO NOTHING;")
    lines.append("INSERT INTO ha.states_raw (time, metadata_id, state, value)")
    lines.append("SELECT v.t, e.id, v.s, v.v FROM (VALUES")
    vals = []
    for t, ent, state, value in sorted(rows):
        v = "NULL::float8" if value is None else f"{float(value)}::float8"
        vals.append(f"  ('{t.isoformat()}'::timestamptz, '{ent}', '{state}', {v})")
    lines.append(",\n".join(vals))
    lines.append(") AS v(t, ent, s, v) JOIN ha.entities e ON e.entity_id = v.ent")
    lines.append("ON CONFLICT DO NOTHING;")
    return "\n".join(lines) + "\n"
