from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from ..data import Archive


@dataclass(frozen=True)
class TrainingSet:
    """What a model may look at when predicting `target`. Nothing in it is from `target` or later."""

    target: date
    days: list[date]  # complete, recorded days before target, oldest first
    occ: dict[date, set[int]]  # per day: slots with a cold-start draw (the label)
    archive: Archive  # raw inputs (presence, day stats) for models that want features; filter by date yourself


class Model(Protocol):
    id: str

    def predict(self, ts: TrainingSet) -> list[float]:
        """Probability (0..1) of at least one cold-start draw in each of the target day's 96 slots."""
        ...
