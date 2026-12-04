"""Aligned indicator series. Each value uses candles through its own index."""
from dataclasses import dataclass
from statistics import mean, pstdev

from btst_regimes import wilder


@dataclass(frozen=True)
class Indicators:
    ema_fast: list
    ema_slow: list
    plus_di: list
    minus_di: list
    adx: list
    atr: list
    supertrend: list
    supertrend_bullish: list
    rsi: list
    band_width: list


def ema(values, period):
    result = [None] * (period - 1)
    average = mean(values[:period])
    result.append(average)
    for value in values[period:]:
        average += (value - average) * 2 / (period + 1)
        result.append(average)
    return result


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


def calculate(bars, cfg, *, bands=False):
    closes = [bar.close for bar in bars]
    true_ranges, up_moves, down_moves, gains, losses = [], [], [], [], []
    for previous, bar in zip(bars, bars[1:]):
        true_ranges.append(max(bar.high - bar.low, abs(bar.high - previous.close),
                               abs(bar.low - previous.close)))
        up, down = bar.high - previous.high, previous.low - bar.low
        up_moves.append(up if up > max(down, 0) else 0)
        down_moves.append(down if down > max(up, 0) else 0)
        change = bar.close - previous.close
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    plus, minus, dx = [None] * cfg.dmi_period, [None] * cfg.dmi_period, []
    for tr, up, down in zip(wilder(true_ranges, cfg.dmi_period),
                            wilder(up_moves, cfg.dmi_period), wilder(down_moves, cfg.dmi_period)):
        p, m = (100 * up / tr, 100 * down / tr) if tr else (0, 0)
        plus.append(p)
        minus.append(m)
        dx.append(100 * abs(p - m) / (p + m) if p + m else 0)
    adx = [None] * (cfg.dmi_period + cfg.adx_period - 1) + list(wilder(dx, cfg.adx_period))
    atr = [None] * cfg.atr_period + list(wilder(true_ranges, cfg.atr_period))
    rsi = [None] * cfg.rsi_period + [
        100 * gain / (gain + loss) if gain + loss else 50
        for gain, loss in zip(wilder(gains, cfg.rsi_period), wilder(losses, cfg.rsi_period))
    ]
    trend, bullish = supertrend(bars, true_ranges, cfg.trend_atr_period, cfg.trend_multiplier)
    widths = [None] * len(bars)
    if bands:
        for end in range(cfg.bollinger_period, len(bars) + 1):
            window = closes[end - cfg.bollinger_period:end]
            widths[end - 1] = 2 * cfg.bollinger_deviations * pstdev(window) / mean(window)
    return Indicators(ema(closes, cfg.ema_fast), ema(closes, cfg.ema_slow),
                      plus, minus, adx, atr, trend, bullish, rsi, widths)
