"""Models that turn history into a probability per 15-minute slot of the target day.

To add one (LightGBM, River, Chronos-Bolt, ...): implement `Model` in a new module and register it below.
The backtest and the API then score it exactly like the others (`?model=<id>`).
"""

from .base import Model, TrainingSet
from .naive import LastWeek
from .tsb import TSB

REGISTRY: dict[str, type] = {
    TSB.id: TSB,
    LastWeek.id: LastWeek,
}
DEFAULT_MODEL = TSB.id


def get_model(model_id: str) -> Model:
    try:
        return REGISTRY[model_id]()
    except KeyError:
        raise KeyError(model_id) from None


__all__ = ["DEFAULT_MODEL", "REGISTRY", "Model", "TrainingSet", "get_model"]
