"""Score and explain completed cash-equity signals."""
from dataclasses import asdict
from datetime import timedelta

from indicators import equity as indicators
from . import bearish_filters, pattern_detector
from market_data.candle_manager import DataUnavailable, slot_volume_ratios


def score(ctx, daily, daily_ind, relative_strength, setups):
    cfg, weight, intraday, i = ctx.cfg, ctx.cfg.weights, ctx.indicators, ctx.last
    bar = ctx.bars[i]
    relative_volume = ctx.volume(i)
    extension = (bar.close - intraday.ema_fast[i]) / intraday.atr[i]
    points = {
        "confirmed_setup": weight.setup if setups else 0,
        "daily_ema_alignment": weight.daily_ema_alignment if daily_ind.ema_fast[-1] > daily_ind.ema_slow[-1] else 0,
        "daily_above_ema": weight.daily_above_ema if daily[-1].close > daily_ind.ema_fast[-1] else 0,
        "daily_bullish_dmi": weight.daily_bullish_dmi if daily_ind.plus_di[-1] > daily_ind.minus_di[-1] else 0,
        "daily_adx_strength": weight.daily_adx_strength if daily_ind.adx[-1] > cfg.adx_min else 0,
        "daily_adx_rising": weight.daily_adx_rising
        if daily_ind.adx[-1] > daily_ind.adx[-1 - cfg.adx_rising_sessions] else 0,
        "daily_supertrend": weight.daily_supertrend if daily_ind.supertrend_bullish[-1] else 0,
        "intraday_above_ema": weight.intraday_above_ema if bar.close > intraday.ema_fast[i] else 0,
        "close_strength": weight.close_strength if bar.close_strength >= cfg.close_strength else 0,
        "extended_price": weight.extended_price if extension > cfg.extension_atr else 0,
    }
    points["volume"] = max(
        weight.volume_moderate if relative_volume >= cfg.moderate_volume else 0,
        weight.volume_high if relative_volume > cfg.high_volume else 0,
    )
    points["relative_strength"] = max(
        weight.relative_strength_positive if relative_strength is not None and relative_strength > 0 else 0,
        weight.relative_strength_high if relative_strength is not None and relative_strength > cfg.relative_high else 0,
    )
    return points, extension


def latest(ind):
    return {**{name: values[-1] for name, values in vars(ind).items()},
            "supertrend_flipped_bullish": ind.supertrend_bullish[-1] and ind.supertrend_bullish[-2] is False}


def evaluate(daily, previous, current, benchmark_return, cfg):
    """Evaluate a validated series in the order prescribed by the rulebook."""
    ratios = slot_volume_ratios(previous, current)
    bars = [bar for session in previous for bar in session] + current
    daily_ind = indicators.calculate(daily, cfg)
    intraday_ind = indicators.calculate(bars, cfg, bands=True)
    if intraday_ind.atr[-1] <= 0:
        raise DataUnavailable("no usable intraday ATR")
    ctx = pattern_detector.Context(bars, intraday_ind, ratios, cfg)
    matches, pending = pattern_detector.detect(ctx)
    warnings = bearish_filters.detect(ctx)

    bar = current[-1]
    relative = None if benchmark_return is None else bar.close / daily[-cfg.relative_sessions].close - 1 - benchmark_return
    points, extension = score(ctx, daily, daily_ind, relative, matches)
    primary = max(matches, key=lambda match: match.strength, default=None)
    total = sum(points.values())
    reasons = [warning["code"] for warning in warnings]
    labels = [match.label for match in matches]
    if pending:
        labels.append("PENDING_RETEST")
    if primary is None:
        reasons.append("PENDING_RETEST" if pending else "NO_CONFIRMED_BULLISH_SETUP")
    if total < cfg.minimum_score:
        reasons.append("SCORE_BELOW_MINIMUM")

    # Audit-only comparison with the legacy 30-calendar-day threshold.
    cutoff = bar.timestamp.date() - timedelta(days=30)
    old_close = next((old.close for old in reversed(daily) if old.timestamp.date() <= cutoff), None)
    momentum = bar.close / old_close - 1 if old_close else None
    daily_values = latest(daily_ind)
    daily_values.pop("band_width")
    daily_values["adx_comparison"] = daily_ind.adx[-1 - cfg.adx_rising_sessions]
    return {
        "daily_as_of": daily[-1].timestamp.date().isoformat(),
        "signal_candle_start": bar.timestamp.isoformat(),
        "signal_close": bar.close,
        "primary_setup": primary.label if primary else None,
        "setup_strength": primary.strength if primary else None,
        "detected_patterns": labels,
        "setup_details": [asdict(match) for match in matches],
        "bearish_warnings": warnings,
        "daily_indicators": daily_values,
        "intraday_indicators": latest(intraday_ind),
        "volume_ratio": ctx.volume(ctx.last),
        "relative_strength_5d": relative,
        "benchmark_return_5d": benchmark_return,
        "close_strength": bar.close_strength,
        "ema_extension_atr": extension,
        "legacy_momentum_30d": momentum,
        "legacy_momentum_above_9pct": momentum > 0.09 if momentum is not None else None,
        "score_components": points,
        "total_score": total,
        "rejection_reasons": list(dict.fromkeys(reasons)),
    }
