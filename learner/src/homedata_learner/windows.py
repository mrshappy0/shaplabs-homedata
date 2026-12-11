"""Slot probabilities -> preheat windows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from .config import SLOT_MINUTES, Params
from .timeutil import iso, slot_end, slot_start


@dataclass(frozen=True)
class Window:
    """Keep the pipes hot from start to end. Times are UTC."""

    start: datetime
    end: datetime
    probability: float  # chance of at least one cold-start draw in the window

    def to_json(self, tz: ZoneInfo) -> dict:
        return {"start": iso(self.start, tz), "end": iso(self.end, tz), "probability": round(self.probability, 3)}


def build_windows(probs: list[float], day: date, params: Params, tz: ZoneInfo) -> list[Window]:
    hot = [s for s, p in enumerate(probs) if p >= params.threshold]
    if not hot:
        return []

    groups: list[list[int]] = [[hot[0]]]
    for s in hot[1:]:
        if s - groups[-1][-1] - 1 <= params.merge_gap_slots:
            groups[-1].append(s)
        else:
            groups.append([s])

    max_slots = max(1, params.max_window_minutes // SLOT_MINUTES)
    spans: list[tuple[int, int]] = []
    for g in groups:
        first, last = g[0], g[-1]
        while last - first + 1 > max_slots:
            spans.append((first, first + max_slots - 1))
            first += max_slots
        spans.append((first, last))

    lead = timedelta(minutes=params.lead_minutes)
    out = []
    for first, last in spans:
        none = 1.0
        for s in range(first, last + 1):
            none *= 1.0 - min(max(probs[s], 0.0), 1.0)
        out.append(Window(slot_start(day, first, tz) - lead, slot_end(day, last, tz), 1.0 - none))
    return out
