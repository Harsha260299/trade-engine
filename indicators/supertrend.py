"""Cash-equity Supertrend series."""
from indicators.adx import wilder


def supertrend(bars, ranges, period, multiplier):
    levels = [None] * period
    directions = [None] * period
    upper = lower = None
    bullish = False
    for i, atr in enumerate(wilder(ranges, period), period):
        bar = bars[i]
        midpoint = (bar.high + bar.low) / 2
        ceiling, floor = midpoint + multiplier * atr, midpoint - multiplier * atr
        previous_close = bars[i - 1].close
        if upper is None or ceiling < upper or previous_close > upper:
            upper = ceiling
        if lower is None or floor > lower or previous_close < lower:
            lower = floor
        bullish = bar.close >= lower if bullish else bar.close > upper
        levels.append(lower if bullish else upper)
        directions.append(bullish)
    return levels, directions
