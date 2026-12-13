"""Baseline: the TSB (Teunter-Syntetos-Babai) occurrence estimate per slot.

Hot-water use per 15-minute slot is intermittent demand (mostly zeros). TSB smooths the *probability that demand
occurs* with its own rate, updated every period, so it decays when a habit stops. That probability is exactly what
we need, so only that half of TSB is used here (the demand-size half would estimate gallons).

It runs on two series per slot and blends them:
- the same weekday (Tuesdays for a Tuesday), updated weekly, so it learns weekday habits but slowly;
- the same day type (weekdays or weekends), updated daily, so it is useful after a few days.
The weekday series gets more weight as it collects observations (shrinkage), so the model starts pooled and
becomes weekday-specific by itself as history grows.

The smoothing rate starts as a running mean (rate 1/n) and settles at `beta`, so the first days aren't biased
towards zero. Equivalent to statsforecast's TSB occurrence component with that initialization; written out here
because it is a few lines and saves the image numba/llvmlite.

Finally, people don't respect slot edges: a 06:44 shower and a 06:46 shower land in different slots. Each slot
borrows part of its neighbours' probability (`neighbor_weight`), so a habit that straddles an edge still clears
the threshold. On the synthetic household this lifts the backtest hit rate from ~41% to ~55% at the same waste.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import SLOTS_PER_DAY
from ..timeutil import is_weekend
from .base import TrainingSet


def tsb_probability(observations: list[bool], beta: float) -> float:
    p = 0.0
    for n, occurred in enumerate(observations, start=1):
        rate = max(beta, 1.0 / n)
        p += rate * ((1.0 if occurred else 0.0) - p)
    return p


@dataclass
class TSB:
    id = "tsb"
    beta_weekday: float = 0.2  # weekly updates: about the last 5 same-weekdays matter most
    beta_daytype: float = 0.1  # daily updates: about the last 10 weekdays (or weekend days)
    shrink_days: float = 3.0  # weekday series weight = n / (n + shrink_days)
    neighbor_weight: float = 0.5  # share of the slot before/after that counts towards this slot

    def predict(self, ts: TrainingSet) -> list[float]:
        if not ts.days:
            return [0.0] * SLOTS_PER_DAY
        same_dow = [d for d in ts.days if d.isoweekday() == ts.target.isoweekday()]
        same_type = [d for d in ts.days if is_weekend(d) == is_weekend(ts.target)] or ts.days
        w = len(same_dow) / (len(same_dow) + self.shrink_days)
        out = []
        for s in range(SLOTS_PER_DAY):
            p_type = tsb_probability([s in ts.occ.get(d, ()) for d in same_type], self.beta_daytype)
            p_dow = tsb_probability([s in ts.occ.get(d, ()) for d in same_dow], self.beta_weekday)
            out.append(w * p_dow + (1.0 - w) * p_type)
        k = self.neighbor_weight
        last = SLOTS_PER_DAY - 1
        return [
            1.0 - (1.0 - out[s])
            * (1.0 - k * (out[s - 1] if s > 0 else 0.0))
            * (1.0 - k * (out[s + 1] if s < last else 0.0))
            for s in range(SLOTS_PER_DAY)
        ]
