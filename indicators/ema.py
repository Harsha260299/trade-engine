"""EMA implementations with each strategy's historical seed convention."""
from statistics import mean


def sma_seeded_ema(values, period):
    average = mean(values[:period])
    for value in values[period:]:
        average += (value - average) * 2 / (period + 1)
    return average


def ema(values, period):
    result = [None] * (period - 1)
    average = mean(values[:period])
    result.append(average)
    for value in values[period:]:
        average += (value - average) * 2 / (period + 1)
        result.append(average)
    return result


def series_ema(values, period):
    return values.ewm(span=period, adjust=False, min_periods=period).mean()


def alpha(period):
    return 2 / (period + 1)


def step(previous, value, period):
    return previous + alpha(period) * (value - previous)
