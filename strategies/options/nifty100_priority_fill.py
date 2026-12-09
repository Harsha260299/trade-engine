"""Fill from NIFTY 100 first, then from the remaining core indices."""
from config.momentum import CORE, MAX_PICKS, N100
from strategies.momentum.variants import eligible_rows, momentum_variants
from strategies.option_strategy import OptionStrategy


def select(rows):
    eligible = eligible_rows(rows)
    first = [{**row, "universe": N100} for row in eligible if N100 in row["universes"]]
    second = [{**row, "universe": next(index for index in CORE if index in row["universes"])}
              for row in eligible
              if N100 not in row["universes"] and set(CORE).intersection(row["universes"])]
    return [{**row, "universe_priority": "", "momentum_rank": rank}
            for rank, row in enumerate((first + second)[:MAX_PICKS], 1)]


STRATEGIES = momentum_variants(
    OptionStrategy("P6", "Pooled Priority Top 5 N-100", select, order=30, uses_momentum_filter=True)
)
