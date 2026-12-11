"""Tunable numbers in one place. Everything else reads them from a Params object, so a backtest can try others."""

from dataclasses import asdict, dataclass

TZ_NAME = "America/Denver"
SLOT_MINUTES = 15
SLOTS_PER_DAY = 24 * 60 // SLOT_MINUTES  # 96 local wall-clock slots; DST days simply have one hour more or less


@dataclass(frozen=True)
class Params:
    # Turning slot probabilities into windows
    threshold: float = 0.35  # a slot at or above this probability gets preheated
    lead_minutes: int = 5  # a window opens this long before its first slot (one run takes ~30 s)
    merge_gap_slots: int = 1  # hot slots separated by at most this many cold slots become one window
    max_window_minutes: int = 90  # longer stretches are split into several windows

    # What counts as a use worth preheating for, and as a hit
    warm_minutes: int = 20  # pipes stay usefully hot this long after hot water flowed (~1.5 °F/min cooling)
    tail_minutes: int = 5  # a draw this soon after a window ends still finds the pipes hot
    min_draw_seconds: float = 10.0  # shorter draws are ignored for training and scoring

    # When the model is allowed to answer at all
    min_history_days: int = 7

    def as_dict(self) -> dict:
        return asdict(self)
