"""Registered paper portfolios and their strategy variants."""
from dataclasses import dataclass
from importlib import import_module
from pkgutil import iter_modules

from risk.profiles import VARIANTS
from strategies import options
from strategies.option_strategy import OptionStrategy


@dataclass(frozen=True)
class Portfolio:
    name: str
    strategies: tuple[str, ...]


def discover_options():
    strategies = {}
    for module_info in iter_modules(options.__path__, prefix=f"{options.__name__}."):
        if module_info.ispkg or module_info.name.rsplit(".", 1)[-1].startswith("_"):
            continue
        module = import_module(module_info.name)
        for strategy in getattr(module, "STRATEGIES", ()):
            if (not isinstance(strategy, OptionStrategy) or not strategy.strategy_id.strip()
                    or not strategy.name.strip() or not callable(strategy.select)
                    or strategy.source not in ("minute", "regime", "pooled-trend")):
                raise ValueError(f"Invalid options strategy in {module.__name__}")
            if strategy.strategy_id in strategies:
                raise ValueError(f"Duplicate options strategy ID {strategy.strategy_id} in {module.__name__}")
            strategies[strategy.strategy_id] = strategy
    return tuple(sorted(strategies.values(), key=lambda strategy: strategy.order))


OPTION_RULES = discover_options()
OPTION_STRATEGIES = {strategy.strategy_id: strategy.name for strategy in OPTION_RULES}

PORTFOLIOS = {
    "options": Portfolio("Momentum, MACD and Regimes", tuple(OPTION_STRATEGIES)),
    "closing-strength": Portfolio("Closing Strength", VARIANTS),
    "cash-equity": Portfolio("Cash-equity BTST", ("Cash-equity BTST",)),
}
DEFAULT_PORTFOLIOS = ("options",)
