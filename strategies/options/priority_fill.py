"""Fill in index-priority order, ranked by momentum within each index."""
from config.momentum import CORE, MAX_PICKS, MOMENTUM_MIN, UNIVERSES
from strategies.momentum.variants import eligible_rows, momentum_variants
from strategies.option_strategy import OptionStrategy


def priority_fill(rows, condition):
    picks, chosen = [], set()
    for priority, (universe, _) in enumerate(UNIVERSES, 1):
        # A stock in several indices counts only under its highest-priority one.
        eligible = sorted(
            (row for row in rows
             if next((index for index in CORE if index in row["universes"]), None) == universe
             and row["momentum"] > MOMENTUM_MIN and condition(row)),
            key=lambda row: (-row["momentum"], row["symbol"]),
        )
        for rank, row in enumerate(eligible, 1):
            if len(picks) == MAX_PICKS:
                return picks
            if row["symbol"] not in chosen:
                chosen.add(row["symbol"])
                picks.append({**row, "universe": universe,
                              "universe_priority": priority, "momentum_rank": rank})
    return picks


def select(rows):
    return priority_fill(eligible_rows(rows), lambda row: True)


STRATEGIES = momentum_variants(
    OptionStrategy("PF", "Priority Fill", select, order=10, uses_momentum_filter=True)
)
