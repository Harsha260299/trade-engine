"""Pooled Top 5 signals and ranking shared by the eight paper variants."""
from math import inf
from statistics import mean

from config.momentum import MAX_PICKS
from indicators.adx import directional_series
from indicators.ema import ema
from strategies.option_strategy import OptionStrategy


SOURCE = "pooled-trend"
COMPARISON_ID = "P5"
VARIANTS = (
    ("P5_TREND", "Bullish Trend, No MACD", None),
    ("P5_TREND_MACD_F", "Strong Bullish MACD", "F"),
    ("P5_TREND_MACD_AB", "Bullish Trend and Momentum", "AB"),
    ("P5_TREND_MACD_A", "MACD Above Zero", "A"),
    ("P5_TREND_MACD_B", "MACD Above Signal", "B"),
    ("P5_TREND_ADX", "Bullish Trend with Rising ADX", "rising_adx"),
    ("P5_TREND_INDEX", "Bullish Trend with Index Outperformance", "index_lead"),
    ("P5_LIQUIDITY", "Liquidity-Only Benchmark", "liquidity"),
)


def signals(bars, current, reference_volume):
    """Return 15-minute trend signals and matched-cutoff relative volume."""
    closes = [bar.close for bar in bars]
    ema20, ema50 = ema(closes, 20), ema(closes, 50)[-1]
    plus, minus, adx = directional_series([(bar.high, bar.low, bar.close) for bar in bars])
    return {
        "trend": closes[-1] > ema20[-1] > ema50 and ema20[-1] > ema20[-4]
        and plus[-1] > minus[-1] and adx[-1] >= 20,
        "ema20": ema20[-1], "ema50": ema50, "ema20_prior": ema20[-4],
        "plus_di": plus[-1], "minus_di": minus[-1],
        "adx": adx[-1], "adx_change": adx[-1] - adx[-4],
        "rising_adx": adx[-1] > adx[-4],
        "relative_volume": sum(bar.volume for bar in current) / mean(reference_volume),
    }


def qualifies(row, rule):
    if rule == "liquidity":
        return True
    if row.get("trend") is not True:
        return False
    if rule == "AB":
        return row.get("A") is True and row.get("B") is True
    return rule is None or row.get(rule) is True


def with_scores(rows):
    """Percentiles use the full liquidity-qualified base trend pool."""
    trend = [row for row in rows if row.get("trend") is True]
    percentiles = {}
    for field in ("adx", "relative_volume"):
        ranks = {}
        for index, value in enumerate(sorted(row[field] for row in trend)):
            ranks.setdefault(value, index / max(1, len(trend) - 1))
        percentiles[field] = ranks
    return [{**row, "score": 0.6 * percentiles["adx"][row["adx"]]
             + 0.4 * percentiles["relative_volume"][row["relative_volume"]]}
            if row.get("trend") is True else row for row in rows]


def ranked(rows, rule):
    eligible = [row for row in rows if qualifies(row, rule)]
    if rule == "liquidity":
        return sorted(eligible, key=lambda row: (row["spread_percent"], -row["lots_fillable"], row["symbol"]))
    return sorted(eligible, key=lambda row: (
        -row["score"], -(row["momentum"] if row.get("momentum") is not None else -inf), row["symbol"]))


def selector(rule):
    return lambda rows: ranked(rows, rule)[:MAX_PICKS]


STRATEGIES = tuple(
    OptionStrategy(sid, f"Pooled Top 5 — {name} (No 30D > 9% Filter)",
                   selector(rule), source=SOURCE, order=600 + index)
    for index, (sid, name, rule) in enumerate(VARIANTS)
)
RULES = {sid: rule for sid, _, rule in VARIANTS}
