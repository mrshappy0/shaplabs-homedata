"""What the learner knows about the house, independent of where it came from (the database or a test)."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from .config import Params
from .timeutil import day_bounds, slot_of


@dataclass(frozen=True)
class Draw:
    """One real hot-water use (recirculation already masked by features.draws). Times are UTC."""

    start: datetime
    end: datetime
    gallons: float = 0.0
    cold: bool = True  # started at least warm_minutes after the previous draw ended (the pipes had cooled)

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


@dataclass
class Archive:
    """Everything read from the archive, normalized: UTC times, sorted by time."""

    draws: list[Draw]
    covered_days: set[date]  # local days with any Navien data (an outage day is not "no use")
    presence: list[tuple[datetime, str, bool]] = field(default_factory=list)  # (time, person entity, is home)
    day_stats: dict[date, dict] = field(default_factory=dict)  # features.daily_hot_water rows
    data_through: datetime | None = None
    _presence_index: dict | None = field(default=None, repr=False, compare=False)

    def anyone_home(self, at: datetime) -> bool | None:
        """Whether any person.* was home at that instant; None if presence isn't recorded (yet)."""
        if not self.presence:
            return None
        if self._presence_index is None:
            idx: dict[str, tuple[list[datetime], list[bool]]] = {}
            for t, who, home in self.presence:
                times, states = idx.setdefault(who, ([], []))
                times.append(t)
                states.append(home)
            self._presence_index = idx
        known = False
        for times, states in self._presence_index.values():
            i = bisect_right(times, at)
            if i:
                known = True
                if states[i - 1]:
                    return True
        return False if known else None


def mark_cold(draws: list[Draw], warm_minutes: int) -> list[Draw]:
    """Flag draws that began after the pipes had cooled. Only those need a preheat."""
    out: list[Draw] = []
    warm = timedelta(minutes=warm_minutes)
    last_end: datetime | None = None
    for d in sorted(draws, key=lambda x: x.start):
        cold = last_end is None or d.start - last_end >= warm
        out.append(replace(d, cold=cold))
        last_end = d.end if last_end is None else max(last_end, d.end)
    return out


def occurrences(archive: Archive, params: Params, tz: ZoneInfo) -> dict[date, set[int]]:
    """Per local day, the slots in which a cold-start draw began (the training target)."""
    occ: dict[date, set[int]] = {d: set() for d in archive.covered_days}
    for d in archive.draws:
        if not d.cold or d.seconds < params.min_draw_seconds:
            continue
        day, slot = slot_of(d.start, tz)
        occ.setdefault(day, set()).add(slot)
    return occ


def training_days(archive: Archive, target: date, now: datetime, tz: ZoneInfo) -> list[date]:
    """Days a prediction for `target` may learn from: complete, recorded, before target.

    The first recorded day is left out because the archive started part way through it.
    """
    if not archive.covered_days:
        return []
    first = min(archive.covered_days)
    out = []
    for d in sorted(archive.covered_days):
        if d == first or d >= target:
            continue
        if day_bounds(d, tz)[1] > now:
            continue
        out.append(d)
    return out
