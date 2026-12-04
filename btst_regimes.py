"""Stock signals for the five BTST regime paper strategies."""
from math import isfinite
from statistics import mean


BENCHMARKS = {
    "NIFTY 50": "NIFTY",
    "NIFTY 100": "NIFTY100",
    "NIFTY MIDCAP 150": "NIFTYMIDCAP150",
}
STRATEGIES = (
    ("REG_TREND", "Strong Bull Trend", "regime_bull_trend"),
    ("REG_BREAKOUT", "Breakout Regime", "regime_breakout"),
    ("REG_VOLUME", "High-Volume Regime", "regime_high_volume"),
    ("REG_GAP", "Gap Up Continuation", "regime_gap_continuation"),
    ("REG_GAP_VWAP", "Gap + VWAP", "regime_gap_vwap"),
)
LOOKBACK = 20
DAILY_HISTORY = 150
CLOSE_STRENGTH_MIN = 0.85
RELATIVE_VOLUME_MIN = 1.5
GAP_RETENTION_MIN = 0.75
VWAP_TREND_BARS = 2  # 30 minutes using 15-minute candles


def parent_index(universes):
    return next((index for index in BENCHMARKS if index in universes), None)


def price_range(raw):
    """Return high, low and close when the candle has valid prices."""
    try:
        high, low, close = map(float, raw)
    except (TypeError, ValueError):
        return None
    if all(map(isfinite, (high, low, close))) and 0 < low <= close <= high:
        return high, low, close
    return None


def ema(values, period):
    average = mean(values[:period])
    for value in values[period:]:
        average += (value - average) * 2 / (period + 1)
    return average


def wilder(values, period):
    """Wilder smoothing seeded with the first period's arithmetic mean."""
    average = mean(values[:period])
    yield average
    for value in values[period:]:
        average += (value - average) / period
        yield average


def confirmations(daily, period=14):
    gains, losses, tr, plus, minus = [], [], [], [], []
    for (prev_high, prev_low, prev_close), (high, low, close) in zip(daily, daily[1:]):
        change = close - prev_close
        up, down = high - prev_high, prev_low - low
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
        tr.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        plus.append(up if up > max(down, 0) else 0)
        minus.append(down if down > max(up, 0) else 0)

    gain = list(wilder(gains, period))[-1]
    loss = list(wilder(losses, period))[-1]
    rsi = 100 * gain / (gain + loss) if gain + loss else 50.0
    dx = []
    for atr, positive, negative in zip(wilder(tr, period), wilder(plus, period),
                                       wilder(minus, period)):
        plus_di = 100 * positive / atr if atr else 0.0
        minus_di = 100 * negative / atr if atr else 0.0
        total = plus_di + minus_di
        dx.append(100 * abs(plus_di - minus_di) / total if total else 0.0)
    return rsi, list(wilder(dx, period))[-1], plus_di, minus_di


def vwap(bars):
    volume = sum(bar[4] for bar in bars)
    if volume:
        weighted = sum((high + low + close) / 3 * qty for _, high, low, close, qty in bars)
        return weighted / volume
    return None


def evaluate(daily, sessions, today, reference_days, index):
    """Evaluate one stock with its completed daily history and cutoff bars."""
    if len(daily) < 50 or any(day not in sessions or day not in daily for day in reference_days):
        return None
    bars = sessions.get(today)
    if not bars:
        return None

    history = list(daily.values())
    open_price = bars[0][0]
    high, low = max(bar[1] for bar in bars), min(bar[2] for bar in bars)
    price = bars[-1][3]
    previous_close = history[-1][2]
    volume = sum(bar[4] for bar in bars)
    average_volume = mean(sum(bar[4] for bar in sessions[day]) for day in reference_days)
    if volume <= 0 or average_volume <= 0:
        return None

    relative_volume = volume / average_volume
    close_strength = (price - low) / (high - low) if high > low else 0.0
    prior_closes = [bar[2] for bar in history]
    previous_ema20 = ema(prior_closes, 20)
    closes = [*prior_closes, price]
    ema20, ema50 = ema(closes, 20), ema(closes, 50)
    resistance = max(daily[day][0] for day in reference_days)
    breakout = price > resistance
    gap = open_price - previous_close
    retained = (price - previous_close) / gap if gap > 0 else None
    session_vwap, earlier_vwap = vwap(bars), vwap(bars[:-VWAP_TREND_BARS])
    rising_vwap = earlier_vwap is not None and session_vwap > earlier_vwap
    index_return = index[today] / index[reference_days[0]] - 1
    relative_strength = price / daily[reference_days[0]][2] - 1 - index_return
    rsi, adx, plus_di, minus_di = confirmations([*history, (high, low, price)])

    return {
        "regime_price": price, "regime_open": open_price, "regime_high": high, "regime_low": low,
        "regime_close_strength": close_strength, "regime_relative_strength_20d": relative_strength,
        "regime_reference_day": str(reference_days[0]), "regime_index_return_20d": index_return,
        "regime_volume": volume, "regime_average_volume": average_volume,
        "regime_relative_volume": relative_volume, "regime_ema20": ema20, "regime_ema50": ema50,
        "regime_previous_ema20": previous_ema20, "regime_prior_20d_high": resistance,
        "regime_opening_gap": gap / previous_close, "regime_gap_retained": retained,
        "regime_vwap": session_vwap, "regime_earlier_vwap": earlier_vwap,
        "regime_rsi14": rsi, "regime_adx14": adx, "regime_plus_di14": plus_di,
        "regime_minus_di14": minus_di,
        "regime_bull_trend": price > ema20 > ema50 and ema20 > previous_ema20,
        "regime_breakout": breakout,
        "regime_high_volume": relative_volume >= RELATIVE_VOLUME_MIN and price > previous_close,
        "regime_gap_continuation": retained is not None and retained >= GAP_RETENTION_MIN
        and low > previous_close,
        "regime_gap_vwap": gap > 0 and price > session_vwap and rising_vwap,
    }


def rank(rows):
    """Rank the shared eligible pool using percentile ranks and confirmations."""
    eligible = [r for r in rows if r.get("regime_close_strength", 0) >= CLOSE_STRENGTH_MIN]
    scores = dict.fromkeys((r["symbol"] for r in eligible), 0.0)
    for field, weight in (("regime_relative_strength_20d", 35),
                          ("regime_close_strength", 25), ("regime_relative_volume", 20)):
        values = sorted(r[field] for r in eligible)
        # The first position of each value gives equal scores to ties.
        percentiles = {value: i / max(1, len(values) - 1)
                       for i, value in reversed(list(enumerate(values)))}
        for row in eligible:
            scores[row["symbol"]] += weight * percentiles[row[field]]
    for row in eligible:
        score = scores[row["symbol"]] + 10 * row["regime_breakout"]
        score += 5 * (55 <= row["regime_rsi14"] <= 70)
        score += 5 * (row["regime_adx14"] > 20 and row["regime_plus_di14"] > row["regime_minus_di14"])
        row["regime_score"] = score
    return sorted(eligible, key=lambda row: (-row["regime_score"], row["symbol"]))
