"""Momentum and regime thresholds and cutoff windows."""
from datetime import timedelta

from config.settings import CORE, N100, UNIVERSES


# Strategy parameters. Changing these changes which stocks are picked.
# FAST/SLOW/SIGNAL: MACD periods. MOMENTUM_MIN: 0.09 means strictly above 9%.
FAST, SLOW, SIGNAL = 12, 26, 9
MOMENTUM_DAYS = 30
MOMENTUM_MIN = 0.09
MIN_CANDLES = 200
MAX_PICKS = 5
MAX_LOT = 10_000
N100 = "NIFTY 100"
REGIME_CUTOFF = "15:10:00"  # completed 15-minute bars through 15:00 IST
SELECTION_PRICE_AS_OF = "selection_price_as_of_ist"
REGIME_SCAN_FROM = "15:12:00"  # allow the 14:45–15:00 candle to publish
REGIME_WARM_DEADLINE = "15:19:45"
REGIME_SCAN_DEADLINE = "15:24:30"  # leave time for 15:25 entry quote setup
REGIME_BAR = timedelta(minutes=15)
