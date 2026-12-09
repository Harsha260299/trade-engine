"""Wilder smoothing and daily directional-movement confirmations."""
from statistics import mean


def wilder(values, period):
    """Wilder smoothing seeded with the first period's arithmetic mean."""
    average = mean(values[:period])
    yield average
    for value in values[period:]:
        average += (value - average) / period
        yield average


def directional_series(bars, period=14):
    """Aligned Wilder +DI, -DI and ADX for a high/low/close series."""
    tr, plus, minus = [], [], []
    for (prev_high, prev_low, prev_close), (high, low, _) in zip(bars, bars[1:]):
        up, down = high - prev_high, prev_low - low
        tr.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        plus.append(up if up > max(down, 0) else 0)
        minus.append(down if down > max(up, 0) else 0)

    plus_values, minus_values = [None] * period, [None] * period
    dx = []
    for atr, positive, negative in zip(wilder(tr, period), wilder(plus, period),
                                       wilder(minus, period)):
        plus_di = 100 * positive / atr if atr else 0.0
        minus_di = 100 * negative / atr if atr else 0.0
        plus_values.append(plus_di)
        minus_values.append(minus_di)
        total = plus_di + minus_di
        dx.append(100 * abs(plus_di - minus_di) / total if total else 0.0)
    adx = [None] * (2 * period - 1) + list(wilder(dx, period))
    return plus_values, minus_values, adx


def confirmations(daily, period=14):
    changes = [close - prev_close for (_, _, prev_close), (_, _, close) in zip(daily, daily[1:])]
    gain = list(wilder([max(change, 0) for change in changes], period))[-1]
    loss = list(wilder([max(-change, 0) for change in changes], period))[-1]
    rsi = 100 * gain / (gain + loss) if gain + loss else 50.0
    plus, minus, adx = directional_series(daily, period)
    return rsi, adx[-1], plus[-1], minus[-1]
