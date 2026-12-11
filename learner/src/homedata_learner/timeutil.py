"""Local days and 15-minute slots.

All instants inside the learner are UTC datetimes. Python compares and subtracts two datetimes that share a
ZoneInfo by wall clock, which is wrong across DST changes, so local times are only built for slot math and output.
"""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import SLOT_MINUTES, SLOTS_PER_DAY, TZ_NAME

UTC = timezone.utc


def local_tz() -> ZoneInfo:
    return ZoneInfo(TZ_NAME)


def to_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        raise ValueError("naive datetime")
    return ts.astimezone(UTC)


def day_start(d: date, tz: ZoneInfo) -> datetime:
    """Local midnight of d, as UTC."""
    return datetime.combine(d, time(0), tzinfo=tz).astimezone(UTC)


def day_bounds(d: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    return day_start(d, tz), day_start(d + timedelta(days=1), tz)


def slot_start(d: date, slot: int, tz: ZoneInfo) -> datetime:
    """Start of local slot `slot` (0..95) on day d, as UTC."""
    if slot >= SLOTS_PER_DAY:
        return day_start(d + timedelta(days=1), tz)
    minutes = slot * SLOT_MINUTES
    return datetime(d.year, d.month, d.day, minutes // 60, minutes % 60, tzinfo=tz).astimezone(UTC)


def slot_end(d: date, slot: int, tz: ZoneInfo) -> datetime:
    return slot_start(d, slot + 1, tz)


def slot_of(ts: datetime, tz: ZoneInfo) -> tuple[date, int]:
    """(local day, slot index) that an instant falls in."""
    local = ts.astimezone(tz)
    return local.date(), (local.hour * 60 + local.minute) // SLOT_MINUTES


def local_day(ts: datetime, tz: ZoneInfo) -> date:
    return ts.astimezone(tz).date()


def iso(ts: datetime, tz: ZoneInfo) -> str:
    return ts.astimezone(tz).isoformat(timespec="seconds")


def is_weekend(d: date) -> bool:
    return d.isoweekday() >= 6
