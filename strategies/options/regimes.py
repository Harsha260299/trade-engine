"""Select each regime setup from the ranked 15-minute screen."""
from config.momentum import MAX_PICKS
from strategies.option_strategy import OptionStrategy
from strategies.regimes.strategy import STRATEGIES as REGIME_SIGNALS
from strategies.stop_loss import with_stop_loss
from strategies.trailing_stop_loss import with_trailing_stop_loss


def regime_selector(signal):
    def select(rows):
        picks = [row for row in rows if row[signal]][:MAX_PICKS]
        return [{**row, "universe": row["regime_parent_index"],
                 "universe_priority": "", "momentum_rank": "", "regime_rank": rank}
                for rank, row in enumerate(picks, 1)]
    return select


STRATEGIES = tuple(
    with_trailing_stop_loss(with_stop_loss(
        OptionStrategy(strategy_id, name, regime_selector(signal), source="regime", order=200)
    ))
    for strategy_id, name, signal in REGIME_SIGNALS
)
