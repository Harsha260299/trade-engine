"""Build the existing fixed-stop, no-stop and MACD momentum variants."""
from dataclasses import replace

from config.momentum import MAX_LOT, MIN_CANDLES, MOMENTUM_MIN
from strategies.momentum.macd_filters import MACD_FILTERS
from strategies.stop_loss import with_stop_loss
from strategies.trailing_stop_loss import with_trailing_stop_loss


def eligible_rows(rows):
    return sorted(
        (row for row in rows
         if row["momentum"] > MOMENTUM_MIN
         and row["lot_size"] is not None and row["lot_size"] <= MAX_LOT),
        key=lambda row: (-row["momentum"], row["symbol"]),
    )


def macd_selector(select, condition):
    def filtered(rows):
        return select([row for row in rows if row["candles"] >= MIN_CANDLES and condition(row)])
    return filtered


def momentum_variants(strategy):
    base = with_trailing_stop_loss(strategy)
    fixed = with_stop_loss(base)
    no_stop = replace(base, strategy_id=f"{base.strategy_id}_NSL",
                      name=f"{base.name} (No SL)")
    macd = tuple(
        replace(fixed, strategy_id=f"{base.strategy_id}_MACD_{number}",
                name=f"{base.name} - {label}", order=base.order + 100,
                select=macd_selector(base.select, condition))
        for number, (label, condition) in MACD_FILTERS.items()
    )
    return (fixed, no_stop, *macd)
