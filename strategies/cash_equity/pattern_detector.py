"""Causal bullish setup detection on completed 15-minute candles."""
from dataclasses import dataclass
from statistics import mean


@dataclass(frozen=True)
class Match:
    label: str
    strength: float
    level: float | None = None


def swings(bars, span, *, highs):
    values = [bar.high if highs else -bar.low for bar in bars]
    result = []
    for i in range(span, len(bars) - span):
        value = values[i]
        if value > max(values[i - span:i]) and value >= max(values[i + 1:i + span + 1]):
            result.append((i, value if highs else -value))
    return result


@dataclass
class Context:
    bars: list
    indicators: object
    volume_ratios: dict
    cfg: object

    def __post_init__(self):
        self.last = len(self.bars) - 1
        self.swing_highs = swings(self.bars, self.cfg.swing_span, highs=True)
        self.swing_lows = swings(self.bars, self.cfg.swing_span, highs=False)

    def known_swings(self, index, *, highs):
        pivots = self.swing_highs if highs else self.swing_lows
        return [(i, level) for i, level in pivots
                if index - self.cfg.swing_lookback <= i and i + self.cfg.swing_span < index]

    def volume(self, index):
        return self.volume_ratios.get(self.bars[index].timestamp) or 0

    def recent_today(self, count, *, before=None):
        end = self.last + 1 if before is None else before
        today = self.bars[self.last].timestamp.date()
        return [i for i in range(max(0, end - count), end) if self.bars[i].timestamp.date() == today]


def confirmation(label, bar, *preferences, level=None):
    return Match(label, bar.close_strength + (mean(preferences) if preferences else 0), level)


def impulse_pullback(ctx):
    cfg, bars, i = ctx.cfg, ctx.bars, ctx.last
    current = bars[i]
    if not (current.close > current.open and current.close > bars[i - 1].high):
        return None
    matches = []
    for length in range(cfg.pullback_candles[0], cfg.pullback_candles[1] + 1):
        start_pullback = i - length
        pullback = bars[start_pullback:i]
        trough = min(bar.low for bar in pullback)
        for length_impulse in range(cfg.impulse_candles[0], cfg.impulse_candles[1] + 1):
            start = start_pullback - length_impulse
            if start < 0:
                continue
            impulse = bars[start:start_pullback]
            origin = impulse[0].open
            peak = max(bar.high for bar in impulse)
            rise = peak - origin
            if rise <= 0 or impulse[-1].close - origin < cfg.impulse_atr * ctx.indicators.atr[i]:
                continue
            retracement = (peak - trough) / rise
            if not cfg.retracement[0] <= retracement <= cfg.retracement[1]:
                continue
            floor = min(bar.close for bar in pullback)
            if floor < origin:
                continue
            tolerance = cfg.retest_atr * ctx.indicators.atr[i]
            levels = [origin, *(level for _, level in ctx.known_swings(start_pullback, highs=False))]
            holds_support = any(abs(trough - level) <= tolerance and floor >= level for level in levels)
            holds_ema = (all(bars[j].close >= ctx.indicators.ema_fast[j] for j in range(start_pullback, i))
                         and any(abs(bars[j].low - ctx.indicators.ema_fast[j]) <= tolerance
                                 for j in range(start_pullback, i)))
            if holds_ema or holds_support:
                lower_volume = mean(bar.volume for bar in pullback) < mean(bar.volume for bar in impulse)
                matches.append(confirmation("IMPULSE_PULLBACK", current, lower_volume))
    return max(matches, key=lambda match: match.strength, default=None)


def continuation(ctx):
    i, cfg, ind = ctx.last, ctx.cfg, ctx.indicators
    bar = ctx.bars[i]
    level = max(item.high for item in ctx.bars[i - cfg.breakout_lookback:i])
    if (bar.close > ind.ema_fast[i] > ind.ema_slow[i] and ind.ema_fast[i] > ind.ema_fast[i - 1]
            and bar.close > level and ctx.volume(i) >= cfg.continuation_volume):
        return confirmation("TREND_CONTINUATION", bar, ind.plus_di[i] > ind.minus_di[i],
                            ind.adx[i] > cfg.adx_min or ind.adx[i] > ind.adx[i - 1], level=level)
    return None


def bullish_breakouts(ctx, index):
    bar = ctx.bars[index]
    if ctx.volume(index) < ctx.cfg.breakout_volume:
        return []
    margin = ctx.cfg.breakout_atr * ctx.indicators.atr[index]
    return [level for _, level in ctx.known_swings(index, highs=True)
            if ctx.bars[index - 1].close <= level < bar.close and bar.close - level >= margin]


def support_flip(ctx):
    """A live breakout is pending until a completed candle retests its level."""
    cfg, bars, i = ctx.cfg, ctx.bars, ctx.last
    bar = bars[i]
    pending = False
    for breakout in reversed(ctx.recent_today(cfg.retest_candles + 1)):
        for level in sorted(bullish_breakouts(ctx, breakout), reverse=True):
            following = range(breakout + 1, i + 1)
            if any(bars[j].close < level for j in following):
                continue
            retests = [j for j in following if bars[j].close > level and
                       abs(bars[j].low - level) <= cfg.retest_atr * ctx.indicators.atr[j]]
            if retests and retests[0] == i:
                return confirmation("RESISTANCE_TO_SUPPORT_FLIP", bar, level=level), False
            if not retests and i - breakout < cfg.retest_candles:
                pending = True
    return None, pending


def percentile(values, fraction):
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    index = int(position)
    return ordered[index] + (position - index) * (ordered[min(index + 1, len(ordered) - 1)] - ordered[index])


def expansion(ctx):
    cfg, i, ind = ctx.cfg, ctx.last, ctx.indicators
    bar = ctx.bars[i]
    preceding = ind.band_width[i - 1 - cfg.compression_lookback:i - 1]
    if ind.band_width[i - 1] > percentile(preceding, cfg.compression_percentile):
        return None
    level = max(item.high for item in ctx.bars[i - cfg.breakout_lookback:i])
    if (bar.close > level and bar.high - bar.low >= cfg.expansion_atr * ind.atr[i]
            and ctx.volume(i) >= cfg.expansion_volume):
        return confirmation("COMPRESSION_TO_EXPANSION", bar, bar.close_strength >= cfg.close_strength,
                            level=level)
    return None


def rejection(ctx):
    cfg, i, bars = ctx.cfg, ctx.last, ctx.bars
    bar = bars[i]
    body = bar.close - bar.open
    if (body <= 0 or bar.open - bar.low < cfg.rejection_wick_multiple * body
            or bar.close_strength < cfg.rejection_close_strength):
        return None
    levels = [ctx.indicators.ema_fast[i - 1],
              *(level for _, level in ctx.known_swings(i, highs=False))]
    for breakout in ctx.recent_today(cfg.swing_lookback, before=i):
        levels.extend(level for level in bullish_breakouts(ctx, breakout)
                      if all(item.close >= level for item in bars[breakout + 1:i]))
    tolerance = cfg.retest_atr * ctx.indicators.atr[i]
    defended = [level for level in levels if abs(bar.low - level) <= tolerance and
                bars[i - 1].close >= level and bar.close > level]
    if defended:
        return confirmation("BULLISH_PRICE_REJECTION", bar, ctx.volume(i) >= cfg.rejection_volume_preference,
                            level=min(defended, key=lambda level: abs(bar.low - level)))
    return None


def detect(ctx):
    flip, pending = support_flip(ctx)
    matches = [item for item in (impulse_pullback(ctx), continuation(ctx), flip, expansion(ctx),
                                 rejection(ctx)) if item is not None]
    return matches, pending
