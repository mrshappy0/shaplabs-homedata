"""Reference point: "same as the same weekday last week". A real model has to beat this to be worth anything."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from ..config import SLOTS_PER_DAY
from .base import TrainingSet


@dataclass
class LastWeek:
    id = "last-week"

    def predict(self, ts: TrainingSet) -> list[float]:
        ref = ts.target - timedelta(days=7)
        if ref not in ts.days:
            return [0.0] * SLOTS_PER_DAY
        hot = ts.occ.get(ref, set())
        return [1.0 if s in hot else 0.0 for s in range(SLOTS_PER_DAY)]
