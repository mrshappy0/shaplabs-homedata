"""Prediction for one day, and the backtest that replays it over past days."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from .config import Params
from .data import Archive, occurrences, training_days
from .models import Model, TrainingSet
from .scoring import score_day, summarize
from .timeutil import day_bounds
from .windows import Window, build_windows


class NotReady(Exception):
    def __init__(self, history_days: int, needed: int):
        super().__init__(f"{history_days} days of history, {needed} needed")
        self.history_days = history_days
        self.needed = needed


@dataclass(frozen=True)
class Prediction:
    target: date
    model_id: str
    days: list[date]
    probs: list[float]
    windows: list[Window]

    def trained_through(self, tz: ZoneInfo) -> datetime | None:
        return day_bounds(self.days[-1], tz)[1] if self.days else None


def predict_day(archive: Archive, model: Model, target: date, now: datetime, params: Params, tz: ZoneInfo,
                occ: dict[date, set[int]] | None = None) -> Prediction:
    days = training_days(archive, target, now, tz)
    if len(days) < params.min_history_days:
        raise NotReady(len(days), params.min_history_days)
    occ = occ if occ is not None else occurrences(archive, params, tz)
    probs = model.predict(TrainingSet(target=target, days=days, occ=occ, archive=archive))
    return Prediction(target, model.id, days, probs, build_windows(probs, target, params, tz))


def backtest(archive: Archive, model: Model, start: date, end: date, now: datetime, params: Params,
             tz: ZoneInfo) -> dict:
    """Replay each recorded day in [start, end] as if predicted the night before, with only the data before it."""
    occ = occurrences(archive, params, tz)
    days_out, skipped = [], {"not_ready": 0, "no_data": 0, "not_finished": 0}
    d = start
    while d <= end:
        if d not in archive.covered_days:
            skipped["no_data"] += 1
        elif day_bounds(d, tz)[1] > now:
            skipped["not_finished"] += 1
        else:
            try:
                p = predict_day(archive, model, d, day_bounds(d, tz)[0], params, tz, occ)
            except NotReady:
                skipped["not_ready"] += 1
            else:
                days_out.append(score_day(d, p.windows, archive, params, tz))
        d += timedelta(days=1)
    return {"model": model.id, "from": start.isoformat(), "to": end.isoformat(), "params": params.as_dict(),
            "totals": summarize(days_out), "skipped_days": skipped, "days": days_out}
