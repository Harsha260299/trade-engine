"""Entry and next-session exits for the eight Pooled Top 5 paper variants."""
import json
import math
from datetime import time, timedelta

from config import options as cfg
from config.momentum import MAX_LOT, MAX_PICKS, REGIME_CUTOFF, REGIME_SCAN_DEADLINE
from core.scheduler import wait_or_stop, wait_until_time
from execution.charges import charges
from market_data.clock import log, now
from market_data.instrument_manager import contracts, feed_instruments, instruments
from market_data.market_calendar import at, expiry_window_clear, next_session
from market_data.option_feed import depth_book
from market_data.quote_manager import spread
from storage.session_journal import read_json, write_json
from storage.trade_repository import TRAILING_STOP_APPLIED
from strategies.momentum import pooled_scan, selection
from strategies.options.pooled_trend import COMPARISON_ID, RULES, STRATEGIES, qualifies, ranked, with_scores


UNFILLED = "Unfilled at 10:00"
TOTAL_FEES = "Total paper charges (₹)"
TOTAL_NET = "Net paper P&L (₹)"
MACD_COLUMNS = dict(zip(
    ("ema_12", "ema_26", "macd", "signal", "histogram", "prev_macd", "prev_signal", "prev_histogram",
     "histogram_change", "A", "B", "C", "D", "E", "F"),
    ("EMA 12", "EMA 26", "MACD", "MACD signal", "MACD histogram", "Previous MACD", "Previous signal",
     "Previous histogram", "Histogram change", "MACD above zero", "MACD above signal",
     "Strengthening momentum", "Fresh bullish crossover", "Bullish crossover above zero", "Strong bullish MACD"),
))
TREND_COLUMNS = {
    "signal_at": "15-minute signal time (IST)", "ema20": "15-minute EMA20", "ema50": "15-minute EMA50",
    "plus_di": "15-minute +DI (14)", "minus_di": "15-minute -DI (14)", "adx": "15-minute ADX (14)",
    "adx_change": "ADX change vs 3 bars prior", "relative_volume": "Relative volume through 15:00",
    "universe": "Benchmark index", "benchmark_relative_return": "Benchmark-relative return",
    "score": "Pooled trend score",
}


def session_path(day, directory=None):
    return (directory if directory is not None else selection.OUT_DIR) / f"pooled_session_{day}.json"


def is_pooled(row):
    return row.get("Strategy ID") in RULES


def settings():
    lots, age, cap = cfg.POOLED_PLANNED_LOTS, cfg.POOLED_QUOTE_AGE_SECONDS, cfg.POOLED_SPREAD_CAP_PERCENT
    if type(lots) is not int or not 1 <= lots <= 3 or not 0 < age <= 10 or not 0 < cap <= 2:
        raise ValueError("Pooled settings require one to three lots, a quote age up to 10s and a spread cap up to 2%")
    return lots, age, cap


def book_details(reading):
    if reading.status != "fresh":
        book = {"stamp": reading.stamp.isoformat()} if reading.stamp else {}
        return book, f"{reading.status.capitalize()} market depth"
    try:
        book = depth_book(reading.value)
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}, "Invalid market depth"
    if any(value is not None and not math.isfinite(value) for value in book.values()):
        return {"stamp": reading.stamp.isoformat()}, "Invalid market depth"
    book["stamp"] = reading.stamp.isoformat()
    return book, None


def entry_liquidity(reading, lot_size, planned_lots, cap):
    book, failure = book_details(reading)
    bid, ask = book.get("bid"), book.get("ask")
    bid_qty, ask_qty = book.get("bid_qty"), book.get("ask_qty")
    capacity, percent = 0, None
    if failure is None:
        if not all(value and math.isfinite(value) and value > 0 for value in (bid, ask, bid_qty, ask_qty)) or ask < bid:
            failure = "Invalid two-sided book"
        else:
            capacity = int(min(bid_qty, ask_qty) // lot_size)
            percent = 100 * spread(book)
            if percent > cap and not math.isclose(percent, cap, abs_tol=1e-10):
                failure = "Spread exceeds entry cap"
            elif capacity < planned_lots:
                failure = "Insufficient two-sided quantity"
    return {**book, "spread_percent": percent, "lots_fillable": capacity,
            "supports_lots": [size <= capacity for size in (1, 2, 3)],
            "liquidity_decision": failure or "Passed"}


def exact_calls(chains, day, spots):
    result, rejected = {}, {}
    for symbol, spot in spots.items():
        try:
            contract = contracts(chains[symbol], symbol, spot, day)
            if contract and 0 < contract["lot"] <= MAX_LOT:
                result[symbol] = contract
            else:
                rejected[symbol] = "ATM contract unavailable or exceeds the lot-size limit"
        except (IndexError, KeyError, TypeError, ValueError):
            rejected[symbol] = "ATM contract unavailable in the Groww master"
    return result, rejected


def empty_session(day, status, reason):
    return {"day": str(day), "comparison_strategy_id": COMPARISON_ID, "reason": reason,
            "strategies": {sid: {"status": status, "candidate_count": 0, "pick_count": 0} for sid in RULES},
            "fills": []}


def record_session(day, result):
    write_json(session_path(day), result)
    for sid, outcome in result["strategies"].items():
        log(f"{sid}: {outcome['status']}, {outcome['candidate_count']} candidates, "
            f"{outcome['pick_count']} picks", terminal=False)
    if result.get("reason"):
        log(f"Pooled Top 5 {day}: {result['reason']}")
    return result


def entry_plan(groww, day):
    """Collect paper fills without touching the shared trade CSV."""
    saved = read_json(session_path(day))
    if saved is not None:
        return saved
    clear, expiry = expiry_window_clear(day)
    if not clear and cfg.BLOCK_EXPIRY_WINDOW:
        return record_session(day, empty_session(day, "Skipped", f"Expiry window after {expiry}"))
    try:
        hard_stop = at(day, time.fromisoformat(cfg.ENTRY_HARD_STOP))
        if now() > hard_stop:
            return record_session(day, empty_session(day, "Missed", "Entry window expired"))
        planned, age, cap = settings()
        wait_until_time(at(day, time.fromisoformat(REGIME_CUTOFF)))
        scan = pooled_scan.prepare(groww, day, deadline=at(day, time.fromisoformat(REGIME_SCAN_DEADLINE)))
        if scan is None:
            raise ValueError("15-minute scan unavailable")
        if scan.get("pending"):
            raise ValueError(f"15-minute scan missed the cutoff with {len(scan['pending'])} stocks unchecked")
        if not scan["stocks"]:
            return record_session(day, empty_session(day, "No Trade", "No eligible F&O stocks"))
        if now() > hard_stop:
            return record_session(day, empty_session(day, "Missed", "Scan completed after the entry window"))
        result = snapshot_entry(groww, day, scan, planned, age, cap, hard_stop)
    except (Exception, SystemExit) as error:
        result = empty_session(day, "Data unavailable", str(error))
    return record_session(day, result)


def snapshot_entry(groww, day, scan, planned, age, cap, hard_stop):
    stocks = {row["symbol"]: row for row in scan["stocks"]}
    table = instruments(groww, day)
    relevant = table.loc[(table.exchange == "NSE") & (table.segment == "FNO")
                         & table.underlying_symbol.isin(stocks)]
    chains = dict(iter(relevant.groupby("underlying_symbol", sort=False)))
    cash = feed_instruments(table, "CASH", stocks)
    warm_calls, _ = exact_calls(chains, day, {s: row["price"] for s, row in stocks.items() if "price" in row})
    warm_codes = {info["ce"] for info in warm_calls.values()}
    enter_at = at(day, time.fromisoformat(cfg.ENTRY_QUOTES))
    with (
        groww.feed.watch(prices=cash) as spot_watch,
        groww.feed.watch(depth=feed_instruments(table, "FNO", warm_codes)),
    ):
        wait_until_time(enter_at)
        spot_readings = spot_watch.prices(stocks)
        spots = {s: tick.value for s, tick in spot_readings.items() if tick.status == "fresh"}
        calls, rejected = exact_calls(chains, day, spots)
        rejected.update({s: f"{tick.status.capitalize()} underlying price"
                         for s, tick in spot_readings.items() if s not in spots})
        call_symbols = {info["ce"] for info in calls.values()}
        with groww.feed.watch(depth=feed_instruments(table, "FNO", call_symbols)) as watch:
            reads = watch.depth(call_symbols, max_age=age)
            warm_deadline = min(hard_stop, now() + timedelta(seconds=age))
            while any(reading.status == "missing" for reading in reads.values()) and now() < warm_deadline:
                wait_or_stop(0.25)
                reads = watch.depth(call_symbols, max_age=age)
            books = {s: entry_liquidity(reads[info["ce"]], info["lot"], planned, cap) for s, info in calls.items()}
            available = bool(spots and (not calls or (watch.connected
                             and any(read.stamp is not None for read in reads.values()))))
            pool = with_scores([{**stocks[s], **book} for s, book in books.items()
                                if book["liquidity_decision"] == "Passed"])
            ranked_lists = {sid: ranked(pool, rule) for sid, rule in RULES.items()}
            final_symbols = {calls[row["symbol"]]["ce"] for row in pool}
            final = watch.depth(final_symbols, max_age=age)
            final_books = {s: entry_liquidity(final[calls[s]["ce"]], calls[s]["lot"], planned, cap)
                           for s in {row["symbol"] for row in pool}}
            if final_symbols and not watch.connected:
                available = False
            return select_entries(day, scan, stocks, spots, calls, books, rejected, ranked_lists, final_books,
                                  planned, available=available, in_window=now() <= hard_stop)


def select_entries(day, scan, stocks, spots, calls, books, rejected, ranked_lists, final_books,
                   planned, *, available, in_window):
    result = {"day": str(day), "signal_at": scan["signal_at"], "comparison_strategy_id": COMPARISON_ID,
              "eligible_count": len(stocks), "event_exclusions": scan["event_exclusions"],
              "planned_lots": planned, "data_gaps": scan["gaps"], "contract_rejections": rejected,
              "entry_liquidity": books, "final_liquidity": final_books, "strategies": {}, "fills": []}
    for strategy in STRATEGIES:
        sid = strategy.strategy_id
        rule = RULES[sid]
        ordered = ranked_lists[sid]
        picks = []
        for rank, row in enumerate(ordered, 1):
            symbol = row["symbol"]
            book = final_books[symbol]
            if in_window and available and book["liquidity_decision"] == "Passed":
                picks.append(symbol)
                result["fills"].append(entry_row(day, strategy, row, calls[symbol], spots[symbol],
                                                 book, planned, rank))
                if len(picks) == MAX_PICKS:
                    break
        gap = "macd" if rule in ("A", "B", "AB", "F") else "index" if rule == "index_lead" else None
        trend_gap = rule != "liquidity" and any("trend" in gaps for gaps in scan["gaps"].values())
        rule_gap = gap and any(stocks[s].get("trend") and gap in gaps for s, gaps in scan["gaps"].items())
        spot_gap = any(qualifies(stocks[s], rule) and s not in spots for s in stocks)
        depth_gap = any(qualifies(stocks[s], rule) and book["liquidity_decision"] == "Missing market depth"
                        for snapshot in (books, final_books) for s, book in snapshot.items())
        status = "Filled" if picks else "No Trade"
        if not in_window:
            status = "Missed"
        elif not picks and (not available or trend_gap or rule_gap or spot_gap or depth_gap):
            status = "Data unavailable"
        result["strategies"][sid] = {
            "status": status, "candidate_count": sum(qualifies(row, rule) for row in stocks.values()),
            "liquid_candidate_count": len(ordered), "pick_count": len(picks), "picks": picks,
            "ranked_candidates": [row["symbol"] for row in ordered],
        }
    return result


def entry_row(day, strategy, signal, contract, spot, book, planned, rank):
    lot, ask, symbol = contract["lot"], book["ask"], signal["symbol"]
    status = {**signal, "rank": rank, "entry_liquidity": book, "planned_lots": planned}
    return {
        "Trade key": f"{day}|{symbol}|{strategy.strategy_id}", "Strategy ID": strategy.strategy_id,
        "Strategy": strategy.name, "Entry date": str(day), "Exit date": str(next_session(day)),
        "Company name": signal["company"], "NSE trade code": symbol, "Universe": signal["universe"],
        "Lot size": lot, "Option type": "CE", "ATM CE strike (traded)": contract["strike"],
        "Option expiry": contract["expiry"], "ATM CE trading symbol": contract["ce"],
        "ATM CE entry premium (3:25 PM)": ask, "Entry quote time": book["stamp"],
        "Investment per lot (₹, ATM CE entry premium × lot size)": ask * lot,
        "Stock price at entry (3:25 PM)": spot, "Passes momentum filter": "Not applied",
        "Passes lot size limit": "Yes", "Expiry window clear": "Yes", "Stop-loss applied": "No",
        TRAILING_STOP_APPLIED: "No", "Planned lots": planned, "Paper quantity": planned * lot,
        "Two-sided lots fillable at entry": book["lots_fillable"], "Pooled rank": rank,
        "Liquidity decision": book["liquidity_decision"],
        **{f"Depth supports {n} lot(s)": "Yes" if support else "No"
           for n, support in enumerate(book["supports_lots"], 1)},
        "Entry bid-ask spread %": book["spread_percent"] / 100, "Entry best bid, ATM CE (₹)": book["bid"],
        "Entry best-ask qty": book["ask_qty"], "Entry best-bid qty": book["bid_qty"],
        "Entry ask qty, top 5 levels": book.get("ask5"),
        "Lots fillable at best ask (entry)": int(book["ask_qty"] // lot),
        "30-day momentum %": signal.get("momentum"), "Momentum reference date": signal.get("old_date"),
        "Momentum reference close": signal.get("old_close"), "Day change at stock check": signal.get("day_change"),
        "Previous close (entry day)": signal.get("prev_close"),
        "Strategy details": json.dumps(status, ensure_ascii=False, allow_nan=False),
        **{column: signal.get(key) for key, column in (MACD_COLUMNS | TREND_COLUMNS).items()},
    }


def exit_rows(groww, day, rows):
    """Read one 10:00 depth snapshot for all saved strikes and expiries."""
    cutoff = at(day, time.fromisoformat(cfg.EXIT_TIME))
    _, age, _ = settings()
    window_end = cutoff + timedelta(seconds=age)
    readings = {}
    on_day = {row["ATM CE trading symbol"] for row in rows if row["Exit date"] == str(day)}
    if on_day and now() <= window_end:
        try:
            instruments_by_symbol = feed_instruments(instruments(groww, day), "FNO", on_day)
            with groww.feed.watch(depth=instruments_by_symbol) as watch:
                wait_until_time(cutoff)
                if now() <= window_end:
                    readings = watch.depth(on_day, max_age=age)
        except Exception as error:
            log(f"Pooled Top 5 exit depth unavailable: {error}")
    exit_reason = "10:00 window missed" if now() > window_end else "Missing market depth"
    return [exit_row(row, readings.get(row["ATM CE trading symbol"]) if row["Exit date"] == str(day) else None,
                     exit_reason if row["Exit date"] == str(day) else "Scheduled exit session missed") for row in rows]


def exit_row(row, reading, fallback):
    book, failure = book_details(reading) if reading is not None else ({}, fallback)
    row = row.copy()
    lot, planned = int(row["Lot size"]), int(row["Planned lots"])
    bid, qty = book.get("bid"), book.get("bid_qty")
    if failure is None and (not bid or not qty or not math.isfinite(bid) or not math.isfinite(qty)
                            or qty < lot * planned):
        failure = "Missing bid or insufficient displayed quantity"
    if failure:
        row["ATM CE exit reason"] = UNFILLED
        row["Notes"] = f"{row.get('Notes') or ''} {failure}".strip()
        return row
    buy = float(row["ATM CE entry premium (3:25 PM)"])
    fees = charges(buy, bid, lot, lots_traded=planned)
    gross = (bid - buy) * lot
    net = gross - fees["Total charges per lot (₹)"]
    ask = book.get("ask")
    row.update({
        "ATM CE exit reason": "Time exit 10:00 AM", "ATM CE exit premium (10:00 AM)": bid,
        "ATM CE bid at 10:00 AM": bid, "Exit quote time": book["stamp"],
        "Lots fillable at best bid (exit)": int(qty // lot), "Exit best-bid qty": qty,
        "Exit best ask, ATM CE (₹)": ask, "Exit best-ask qty": book.get("ask_qty"),
        "Exit bid qty, top 5 levels": book.get("bid5"),
        "Exit bid-ask spread %": spread(book) if ask and math.isfinite(ask) and ask >= bid else None,
        "ATM CE P&L per lot (₹, on premium)": gross, "ATM CE premium return %": (bid - buy) / buy,
        "Net P&L per lot after charges (₹)": net, "Net return % after charges": net / (buy * lot),
        TOTAL_FEES: fees["Total charges per lot (₹)"] * planned, TOTAL_NET: net * planned,
        **fees,
    })
    return row
