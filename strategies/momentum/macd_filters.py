"""Momentum EMA state and MACD signals."""
from config.momentum import FAST, SIGNAL, SLOW
from indicators.ema import step


# MACD filters applied on top of each base strategy (flags from evaluate).
MACD_FILTERS = {
    "01": ("MACD Above Zero", lambda f: f["A"]),
    "02": ("MACD Above Signal", lambda f: f["B"]),
    "03": ("Bullish Trend and Momentum", lambda f: f["A"] and f["B"]),
    "04": ("Strengthening Momentum", lambda f: f["C"]),
    "05": ("Fresh Bullish Crossover", lambda f: f["D"]),
    "06": ("Bullish Crossover Above Zero", lambda f: f["E"]),
    "07": ("Strong Bullish MACD", lambda f: f["F"]),
}


def indicator_state(closes):
    """EMA 12, EMA 26 and signal after the last completed candle."""
    # closes are completed days, oldest first. The first close seeds both EMAs;
    # with 200 or more candles the effect of that starting value is negligible.
    fast = slow = closes[0]
    signal = 0.0
    for close in closes[1:]:
        fast = step(fast, close, FAST)
        slow = step(slow, close, SLOW)
        signal = step(signal, fast - slow, SIGNAL)
    return {"ema_fast": fast, "ema_slow": slow, "signal": signal}


def evaluate(state, price):
    """Provisional indicators for today and the condition flags."""
    # Advance the daily indicators once, using today's cutoff price as the close.
    # A: MACD > 0          B: MACD > signal
    # C: histogram > 0 and rising
    # D: fresh crossover   E: D and MACD > 0
    # F: A, B and histogram rising
    prev_macd = state["ema_fast"] - state["ema_slow"]
    prev_signal = state["signal"]
    prev_hist = prev_macd - prev_signal
    fast = step(state["ema_fast"], price, FAST)
    slow = step(state["ema_slow"], price, SLOW)
    macd = fast - slow
    signal = step(prev_signal, macd, SIGNAL)
    hist = macd - signal
    a = macd > 0
    b = macd > signal
    d = b and prev_macd <= prev_signal
    return {
        "ema_12": fast, "ema_26": slow, "macd": macd, "signal": signal,
        "histogram": hist, "prev_macd": prev_macd, "prev_signal": prev_signal,
        "prev_histogram": prev_hist, "histogram_change": hist - prev_hist,
        "A": a, "B": b, "C": hist > 0 and hist > prev_hist, "D": d,
        "E": d and a, "F": a and b and hist > prev_hist,
    }
