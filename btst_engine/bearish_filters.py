"""Confirmed bearish warnings that exclude an otherwise bullish candidate."""


def resistance_flip(ctx):
    i, bars, cfg = ctx.last, ctx.bars, ctx.cfg
    current = bars[i]
    for broken in ctx.recent_today(cfg.retest_candles, before=i):
        margin = cfg.breakout_atr * ctx.indicators.atr[broken]
        for _, level in ctx.known_swings(broken, highs=False):
            if not (bars[broken - 1].close >= level > bars[broken].close
                    and level - bars[broken].close >= margin):
                continue
            retest = any(abs(bars[j].high - level) <= cfg.retest_atr * ctx.indicators.atr[j]
                         and bars[j].close < level
                         for j in range(broken + 1, i + 1))
            if retest and current.close < level and all(bar.close < level for bar in bars[broken + 1:i]):
                return "Established swing support broke and a retest failed to reclaim it", level
    return None


def failed_breakout(ctx):
    i, bars, cfg = ctx.last, ctx.bars, ctx.cfg
    for j in reversed(ctx.recent_today(cfg.warning_lookback)):
        margin = cfg.breakout_atr * ctx.indicators.atr[j]
        for _, level in ctx.known_swings(j, highs=True):
            if not all(bar.close < level for bar in bars[j:i + 1]):
                continue
            intrabar_failure = bars[j - 1].close <= level and bars[j].high - level >= margin
            lost_breakout = (j >= 2 and bars[j - 2].close <= level < bars[j - 1].close
                             and bars[j - 1].close - level >= margin)
            if intrabar_failure or lost_breakout:
                return level
    return None


def momentum_failures(ctx):
    i, ind, bar, cfg = ctx.last, ctx.indicators, ctx.bars[-1], ctx.cfg
    failures = []
    level = failed_breakout(ctx)
    if level is not None:
        failures.append(("FAILED_BREAKOUT", level))
    pivots = ctx.known_swings(i + 1, highs=True)
    bearish_bar = bar.close < bar.open and bar.close_strength <= cfg.bearish_close_strength
    below_ema = bar.close < ind.ema_fast[i]
    if len(pivots) >= 2 and bearish_bar and below_ema and ind.minus_di[i] > ind.plus_di[i]:
        (first, lower_high), (last, higher_high) = pivots[-2:]
        recent = i - last <= cfg.warning_lookback + cfg.swing_span
        if recent and higher_high > lower_high and ind.rsi[last] < ind.rsi[first]:
            failures.append(("CONFIRMED_BEARISH_RSI_DIVERGENCE", higher_high))
    reversal = ind.minus_di[i] > ind.plus_di[i] and ind.minus_di[i - 1] <= ind.plus_di[i - 1]
    if (reversal and ind.adx[i] > ind.adx[i - 1] and below_ema and bearish_bar
            and (bar.close < ctx.bars[i - 1].low or ctx.volume(i) >= cfg.bearish_confirmation_volume)):
        failures.append(("CONFIRMED_BEARISH_DMI_REVERSAL", None))
    return failures


def detect(ctx):
    warnings = []
    flip = resistance_flip(ctx)
    if flip is not None:
        reason, level = flip
        warnings.append({"code": "BEARISH_RESISTANCE_FLIP", "reason": reason, "level": level})
    warnings.extend({"code": "MOMENTUM_FAILURE", "reason": reason, "level": level}
                    for reason, level in momentum_failures(ctx))
    return warnings
