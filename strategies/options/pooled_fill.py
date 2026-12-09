"""Rank stocks from the core indices in one momentum list."""
from config.momentum import CORE
from strategies.momentum.variants import eligible_rows, momentum_variants
from strategies.option_strategy import OptionStrategy


def select(rows):
    core = [row for row in eligible_rows(rows) if set(CORE).intersection(row["universes"])]
    return [{**row, "universe": next(index for index in CORE if index in row["universes"]),
             "universe_priority": "", "momentum_rank": rank}
            for rank, row in enumerate(core[:5], 1)]


STRATEGIES = momentum_variants(
    OptionStrategy("P5", "Pooled Top 5", select, order=20, uses_momentum_filter=True)
)
