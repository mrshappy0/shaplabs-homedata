"""The one scorecard used for live/shadow days and for backtests alike."""

from __future__ import annotations

from datetime import date, timedelta

from zoneinfo import ZoneInfo

from .config import Params
from .data import Archive
from .timeutil import day_bounds
from .windows import Window


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 3) if d else None


def score_day(day: date, windows: list[Window], archive: Archive, params: Params, tz: ZoneInfo) -> dict:
    """Score one finished local day.

    - draws: cold-start draws, i.e. uses that would have found cold pipes. Only these need a preheat.
    - hit: a cold-start draw that began inside a window, or up to tail_minutes after it ended.
    - miss: a cold-start draw outside every window.
    - wasted window: a window in which no draw at all began (the heater ran for nobody).
    - presence_guard: what an "only if someone is home" rule would have changed. Not applied, only measured.
    """
    start, end = day_bounds(day, tz)
    tail = timedelta(minutes=params.tail_minutes)
    day_draws = [d for d in archive.draws if start <= d.start < end and d.seconds >= params.min_draw_seconds]
    cold = [d for d in day_draws if d.cold]

    def covers(w: Window, t) -> bool:
        return w.start <= t <= w.end + tail

    hits = [d for d in cold if any(covers(w, d.start) for w in windows)]
    wasted = [w for w in windows if not any(covers(w, d.start) for d in day_draws)]

    guard = None
    home = [archive.anyone_home(w.start) for w in windows]
    if windows and any(h is not None for h in home):
        kept = [w for w, h in zip(windows, home) if h is not False]
        skipped = [w for w, h in zip(windows, home) if h is False]
        guard = {
            "windows_skipped": len(skipped),
            "wasted_avoided": sum(1 for w in skipped if w in wasted),
            "hits_lost": sum(1 for d in hits if not any(covers(w, d.start) for w in kept)),
        }

    stats = archive.day_stats.get(day, {})

    def minutes(key: str) -> float | None:
        v = stats.get(key)
        return round(float(v) / 60.0, 1) if v is not None else None

    return {
        "date": day.isoformat(),
        "windows": len(windows),
        "window_minutes": round(sum((w.end - w.start).total_seconds() for w in windows) / 60.0, 1),
        "draws": len(cold),
        "all_draws": len(day_draws),
        "hits": len(hits),
        "misses": len(cold) - len(hits),
        "wasted_windows": len(wasted),
        "hit_rate": _rate(len(hits), len(cold)),
        "waste_rate": _rate(len(wasted), len(windows)),
        "recirc_minutes": minutes("recirc_seconds"),
        "burner_minutes": minutes("burner_seconds"),
        "gas_ccf": float(stats["gas_ccf"]) if stats.get("gas_ccf") is not None else None,
        "presence_guard": guard,
    }


def summarize(days: list[dict]) -> dict:
    keys = ("windows", "draws", "hits", "misses", "wasted_windows")
    tot = {k: sum(d[k] for d in days) for k in keys}
    tot["window_minutes"] = round(sum(d["window_minutes"] for d in days), 1)
    tot["days"] = len(days)
    tot["hit_rate"] = _rate(tot["hits"], tot["draws"])
    tot["waste_rate"] = _rate(tot["wasted_windows"], tot["windows"])
    guards = [d["presence_guard"] for d in days if d.get("presence_guard")]
    tot["presence_guard"] = (
        {k: sum(g[k] for g in guards) for k in ("windows_skipped", "wasted_avoided", "hits_lost")} if guards else None
    )
    return tot
