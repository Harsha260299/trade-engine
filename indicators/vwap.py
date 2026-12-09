"""Bar-based volume-weighted average prices."""


def vwap(bars):
    volume = sum(bar[4] for bar in bars)
    if volume:
        weighted = sum((high + low + close) / 3 * qty for _, high, low, close, qty in bars)
        return weighted / volume
    return None
