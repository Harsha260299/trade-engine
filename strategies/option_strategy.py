"""Contract for strategies discovered by the options paper engine."""
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class OptionStrategy:
    strategy_id: str
    name: str
    select: Callable[[list[dict]], list[dict]]
    source: str = "minute"
    order: int = 1000
    uses_momentum_filter: bool = False
    stop_loss: bool = False
    trailing_stop_loss: bool = False
