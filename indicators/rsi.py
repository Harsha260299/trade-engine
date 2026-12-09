"""Wilder RSI for the Closing Strength series."""
from indicators.adx import wilder


def series_rsi(values, period=14):
    change = values.diff().dropna()
    if len(change) < period:
        raise ValueError("Insufficient RSI history")
    gain = list(wilder(change.clip(lower=0).tolist(), period))[-1]
    loss = list(wilder((-change.clip(upper=0)).tolist(), period))[-1]
    if not gain and not loss:
        return 50.0
    return 100.0 if not loss else 100 - 100 / (1 + gain / loss)
