"""One completed 15-minute screen for all Pooled Top 5 paper variants."""
import math
from datetime import time, timedelta

from config.cash_equity import SESSION_CLOSE
from config.momentum import MAX_LOT, MIN_CANDLES, REGIME_CUTOFF
from config.settings import N100, UNIVERSES
from core.scheduler import check_stop, wait_or_stop
from market_data import candle_manager as candles
from market_data.clock import log, now
from market_data.closing_strength_data import events
from market_data.instrument_manager import company_names, instruments, lot_sizes
from market_data.market_calendar import at, next_session, prior_sessions
from market_data.universe_manager import load_universe
from storage.session_journal import read_json, write_json
from strategies.momentum import selection
from strategies.momentum.macd_filters import evaluate
from strategies.options.pooled_trend import signals
from strategies.regimes.strategy import BENCHMARKS


CUTOFF = time(15)
LOOKBACK = 20
POOLED_UNIVERSE = tuple(entry for entry in UNIVERSES if entry[0] != "NIFTY BANK") + ((N100, "nifty100.csv"),)


def scan_path(day):
    return selection.OUT_DIR / f"pooled_scan_{day}.json"


def benchmark(universes):
    return N100 if N100 in universes or "NIFTY 50" in universes else "NIFTY MIDCAP 150"


def intraday(groww, symbol, day, start, *, index=False):
    raw = groww.get_historical_candles(
        exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH, groww_symbol=f"NSE-{symbol}",
        start_time=f"{start} 09:15:00", end_time=f"{day} {REGIME_CUTOFF}",
        candle_interval=groww.CANDLE_INTERVAL_MIN_15, timeout=4,
    )
    return candles.candles(raw.get("candles") or [], index=index)


def stock_signals(bars, day, reference):
    def complete(session, cutoff):
        return candles.complete_intraday(bars, candles.slots(session, cutoff))

    current = complete(day, CUTOFF)
    prior = [complete(session, SESSION_CLOSE) for session in reference]
    cutoff_volumes = [sum(bar.volume for bar in session[:len(current)]) for session in prior]
    if sum(cutoff_volumes) <= 0:
        raise candles.DataUnavailable("Prior 20 sessions have no usable volume through 15:00")
    history = [bar for session in prior for bar in session]
    return signals(history + current, current, cutoff_volumes)


def stock_row(symbol, universes, company, lot, stock, bars, day, reference, index_return):
    parent = benchmark(universes)
    row = {"symbol": symbol, "company": company, "universe": parent, "lot_size": lot,
           "signal_at": at(day, CUTOFF).isoformat()}
    gaps = {}
    cutoff_slots = candles.slots(day, CUTOFF)
    current = bars.get(cutoff_slots[-1])
    first = bars.get(cutoff_slots[0])
    if current is not None:
        row["price"] = current.close
        old = stock.get("old_close")
        if old and math.isfinite(old) and old > 0:
            row.update(momentum=current.close / old - 1, old_date=stock["old_date"], old_close=old)
        previous = stock.get("last_close")
        if previous and math.isfinite(previous) and previous > 0:
            row.update(prev_close=previous, day_change=current.close / previous - 1)
    if first is not None and current is not None and index_return is not None:
        relative = current.close / first.open - 1 - index_return
        row.update(index_return=index_return, benchmark_relative_return=relative, index_lead=relative > 0)
    else:
        gaps["index"] = f"Missing usable opening or 15:00 close for {symbol} or {parent}"
    if (current is not None and stock.get("candles", 0) >= MIN_CANDLES
            and stock.get("last_date") == str(reference[-1])):
        try:
            flags = evaluate(stock, current.close)
            if not all(math.isfinite(value) for value in flags.values()):
                raise ValueError("Non-finite MACD state")
            row.update(flags)
        except (KeyError, TypeError, ValueError):
            gaps["macd"] = "Invalid daily MACD state"
    else:
        gaps["macd"] = "Missing 200 completed daily candles or cutoff price"
    try:
        row.update(stock_signals(bars, day, reference))
    except candles.DataUnavailable as error:
        gaps["trend"] = str(error)
    return row, gaps


def prepare(groww, day, *, deadline):
    cached = read_json(scan_path(day))
    if cached is not None and not cached.get("pending"):
        return cached
    if now() < at(day, time.fromisoformat(REGIME_CUTOFF)):
        return None
    excluded = events(day, next_session(day))
    table = instruments(groww, day)
    members = load_universe(POOLED_UNIVERSE)
    try:
        lots = lot_sizes(table, day)
    except SystemExit as error:
        raise candles.DataUnavailable(str(error)) from error
    names = company_names(table)
    eligible = {s: u for s, u in members.items() if s not in excluded and 0 < lots.get(s, 0) <= MAX_LOT}
    prior = prior_sessions(day, LOOKBACK)
    data = selection.load_prepared() or {}
    daily = data.get("stocks", {}) if data.get("date") == str(day) else {}
    cached = cached or {}
    markets = cached.get("benchmarks", {})
    gaps = {symbol: reason for symbol, reason in cached.get("gaps", {}).items() if symbol in eligible}
    completed = {row["symbol"]: row for row in cached.get("stocks", []) if row["symbol"] in eligible}
    for parent in sorted({benchmark(u) for u in eligible.values()} - markets.keys()):
        if now() >= deadline:
            break
        try:
            bars = intraday(groww, BENCHMARKS[parent], day, day, index=True)
            first, *_, last = candles.complete_intraday(bars, candles.slots(day, CUTOFF))
            markets[parent] = last.close / first.open - 1
        except Exception as error:
            log(f"Pooled Top 5 {parent} cutoff data gap: {error}")
        wait_or_stop(0.3)
    for symbol, universes in eligible.items():
        if symbol in completed:
            continue
        check_stop()
        if now() >= deadline:
            break
        try:
            bars = intraday(groww, symbol, day, prior[0])
        except Exception as error:
            log(f"Pooled Top 5 {symbol} 15-minute data gap: {error}")
            bars = {}
        wait_or_stop(0.3)
        row, missing = stock_row(symbol, universes, names.get(symbol, symbol), lots[symbol],
                                 daily.get(symbol, {}), bars, day, prior, markets.get(benchmark(universes)))
        completed[symbol] = row
        if missing:
            gaps[symbol] = missing
    pending = sorted(eligible.keys() - completed.keys())
    payload = {"signal_at": at(day, CUTOFF).isoformat(), "stocks": list(completed.values()), "gaps": gaps,
               "benchmarks": markets, "pending": pending,
               "eligible_count": len(eligible), "event_exclusions": sorted(excluded & members.keys())}
    write_json(scan_path(day), payload)
    log(f"Pooled Top 5 cutoff scan: {len(completed)}/{len(eligible)} checked, {len(gaps)} with data gaps")
    return payload
