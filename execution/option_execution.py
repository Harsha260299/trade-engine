"""Paper fills and exit settlement for momentum and regime trades."""
import csv
import json
import math
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from queue import Empty

from config.options import (
    BLOCK_EXPIRY_WINDOW, ENTRY_HARD_STOP, ENTRY_QUOTES, EXIT_HARD_STOP, EXIT_START, EXIT_TIME,
    EXIT_STATUS_SECONDS, FEED_SILENCE, MAX_BOOK_AGE, POLL_SECONDS,
)
from core.scheduler import check_stop, clock, wait_or_stop, wait_until
from execution import pooled_option_execution as pooled
from execution.charges import charges, net_result
from market_data.clock import print_status
from market_data.instrument_manager import contracts, session_future
from market_data.market_calendar import expiry_window_clear, is_session as trading_day, next_session as next_trading_day
from market_data.option_feed import depth_book, watch_options
from market_data.quote_manager import book, lots, option_ltps, quote, request_quote, session_confirmed, spread
from reporting.strategy_events import show_stage
from risk import trailing_stoploss as trailing
from storage.trade_repository import TRAILING_STOP_APPLIED, csv_value, read_log, write_log
from strategies.momentum import selection as sel
from strategies.stop_loss import stop_loss_level


def number(value):
    return None if value in (None, "") else float(value)


def margin(groww, symbol, quantity, price):
    """Calculate NRML margin for one futures lot at the paper entry price."""
    order = {
        "trading_symbol": symbol, "quantity": quantity, "price": price,
        "exchange": groww.EXCHANGE_NSE,
        "product": getattr(groww, "PRODUCT_NRML", "NRML"),
        "order_type": getattr(groww, "ORDER_TYPE_LIMIT", "LIMIT"),
        "transaction_type": getattr(groww, "TRANSACTION_TYPE_BUY", "BUY"),
    }
    try:
        response = sel.retry(lambda: groww.get_order_margin_details(
            segment=groww.SEGMENT_FNO, orders=[order]), f"margin {symbol}", 2, client=groww)
        return response.get("total_requirement")
    except Exception:
        return None


def check(groww):
    """Confirm option symbols, quotes and batch LTP work before relying on them."""
    today = sel.now().date()
    spot = groww.get_ltp(segment=groww.SEGMENT_CASH,
                         exchange_trading_symbols="NSE_RELIANCE")["NSE_RELIANCE"]
    found = contracts(sel.instruments(groww, today), "RELIANCE", spot, today)
    sel.log(f"RELIANCE spot {spot}: {found['ce']} / {found['pe']}, "
            f"lot {found['lot']}, futures {[f[1] for f in found['futures']]}")
    sel.log(f"CE quote: {book(quote(groww, groww.SEGMENT_FNO, found['ce']))}")
    sel.log(f"batch LTP: {option_ltps(groww, [found['ce'], found['pe']])}")
    sel.log(f"expiry window clear: {expiry_window_clear(today)}")


# ----- Command: entry -----
def show_entries(day, picks, rows, missing):
    filled = {(row["Strategy ID"], row["NSE trade code"]): row for row in rows}
    outcomes = {}
    for pick in picks:
        sid, symbol = pick["strategy_id"], pick["symbol"]
        row = filled.get((sid, symbol))
        result = missing
        if row:
            premium = row["ATM CE entry premium (3:25 PM)"]
            result = f"Filled | INR {premium:,.2f} x {row.get('Paper quantity') or row['Lot size']} units"
        outcomes.setdefault(f"{sid} | {pick['strategy']}", []).append((symbol, result))
    show_stage("Entry", day, outcomes, persist=True)


def trade_legs(row):
    """Yield entered contracts and their recorded outcomes for terminal reporting."""
    stock = row.get("NSE trade code", "Unknown stock")
    if row.get("ATM CE entry premium (3:25 PM)"):
        yield (row.get("ATM CE trading symbol") or f"{stock} CE",
               row.get("ATM CE exit premium (10:00 AM)"), row.get("ATM CE exit reason"))
    if row.get("ATM PE buy premium (3:25 PM)"):
        yield (row.get("ATM PE trading symbol") or f"{stock} PE",
               row.get("ATM PE sell premium (exit)"), row.get("ATM PE exit reason"))
    for label in ("Near", "Next", "Far"):
        if row.get(f"{label} FUT entry (3:25 PM)"):
            yield (row.get(f"{label} FUT symbol") or f"{stock} {label} FUT",
                   row.get(f"{label} FUT exit (10:00 AM)"), None)


def show_open_trades(day, rows):
    positions = {}
    for row in rows:
        for symbol, price, reason in trade_legs(row):
            if price in (None, "") and not reason:
                key = symbol, row["Exit date"]
                positions[key] = positions.get(key, 0) + 1
    lines = [f"\n{day} | Open paper contracts"]
    for (symbol, exit_day), count in sorted(positions.items()):
        lines.append(f"  {symbol} | Exit scheduled {exit_day} | {count} paper positions")
    if not positions:
        lines.append("  No open paper contracts")
    print_status("\n".join(lines))


def show_exits(day, rows, updated):
    outcomes = {}
    closed = unavailable = pending = 0
    for row in rows:
        finished = bool(row.get("ATM CE exit reason"))
        for symbol, price, reason in trade_legs(row):
            if price not in (None, ""):
                result = f"Closed | INR {float(price):,.2f}"
                closed += 1
            elif finished:
                result = "Exit unavailable"
                unavailable += 1
            else:
                result = "Exit pending"
                pending += 1
            if reason:
                result += f" | {reason}"
            outcomes[symbol, result] = outcomes.get((symbol, result), 0) + 1
    lines = [f"\n{day} | Paper contract exits"]
    for (symbol, result), count in sorted(outcomes.items()):
        lines.append(f"  {symbol} | {result} | {count} paper positions")
    if updated:
        lines.append("  trade_log.csv updated")
    if closed and not (unavailable or pending):
        lines.append(f"  All scheduled paper trades closed ({closed} contract positions)")
    else:
        lines.append(f"  {closed} contract positions closed, {unavailable} exit prices unavailable, {pending} pending")
    print_status("\n".join(lines))


def entry(groww, *, run_legacy=True):
    today = sel.now().date()
    if not trading_day(today):
        raise SystemExit("Not a trading day")
    # Take the scheduled feed snapshot in parallel with the legacy one-minute
    # scan. Only the calling worker writes the common trade ledger.
    with ThreadPoolExecutor(max_workers=1) as worker:
        planned = worker.submit(pooled.entry_plan, groww, today)
        try:
            if run_legacy:
                legacy_entry(groww)
        finally:
            result = planned.result()
            if result["fills"]:
                rows = read_log()
                keys = {row.get("Trade key") for row in rows}
                added = [row for row in result["fills"] if row["Trade key"] not in keys]
                if added:
                    write_log(rows + added)
                    show_stage("Pooled Top 5 Entry", today, {
                        f"{sid} | {outcome['status']}": [(symbol, "Filled") for symbol in outcome.get("picks", ())]
                        for sid, outcome in result["strategies"].items()
                    }, persist=True)


def legacy_entry(groww):
    from core.option_lifecycle import prepared, warm_regimes

    today = sel.now().date()
    if not trading_day(today):
        raise SystemExit("Not a trading day")
    log_rows = read_log()
    if any(r["Entry date"] == str(today) and not pooled.is_pooled(r) for r in log_rows):
        raise SystemExit("Today's entries already exist; not entering twice")

    clear, expiry = expiry_window_clear(today)
    if not clear and BLOCK_EXPIRY_WINDOW:
        sel.log(f"No entry: expiry window after the {expiry} expiry (R7)")
        return

    # Selection at 3:20 PM; reused unchanged if this run is a restart.
    table = sel.instruments(groww, today)
    future = session_future(table, today)
    picks_file = sel.OUT_DIR / f"picks_{today}.csv"
    if not sel.selection_ready(picks_file):
        if (sel.REGIME_SCAN_FROM <= clock() < sel.REGIME_WARM_DEADLINE
                and not sel.regime_snapshot_path(today).exists() and prepared(today)):
            warm_regimes(groww, today)
        if clock() < "15:20:00":
            sel.log("Entry setup ready. Momentum and MACD selection starts at 15:20 IST "
                    "using today's latest completed one-minute candles")
        wait_until("15:20:00")
        if not session_confirmed(groww, today, future, fresh=True):
            raise SystemExit("NSE cash and F&O session unconfirmed at selection")
        sel.select(groww, test=False, stop_check=check_stop)
    with open(picks_file, newline="", encoding="utf-8") as handle:
        picks = list(csv.DictReader(handle))
    if not picks:
        sel.log("No stock qualified for any strategy")
        return

    # Unique stocks, most-used first, so quotes go where they matter most.
    usage = {}
    for p in picks:
        usage[p["symbol"]] = usage.get(p["symbol"], 0) + 1
    codes = sorted(usage, key=lambda c: -usage[c])
    wait_until(ENTRY_QUOTES)
    if clock() > ENTRY_HARD_STOP:
        show_entries(today, picks, (), "Missed entry window")
        sel.log("Entry missed: started after the quote window")
        return
    if not session_confirmed(groww, today, future, fresh=True):
        raise SystemExit("NSE cash and F&O session unconfirmed at entry")

    # 1) Stock prices, needed to choose the ATM strike.
    stock, found = {}, {}
    for code in codes:
        stock[code] = book(quote(groww, groww.SEGMENT_CASH, code))
        spot = stock[code].get("ltp")
        if spot:
            found[code] = contracts(table, code, spot, today)

    # 2) Traded ATM CE, 3) futures, 4) comparison ATM PE, in priority order.
    ce, pe, fut = {}, {}, {}
    for code in codes:
        if found.get(code) and clock() <= ENTRY_HARD_STOP:
            ce[code] = book(quote(groww, groww.SEGMENT_FNO, found[code]["ce"]))
    for code in codes:
        for _, symbol, _ in (found.get(code) or {}).get("futures", []):
            if clock() <= ENTRY_HARD_STOP:
                fut[symbol] = book(quote(groww, groww.SEGMENT_FNO, symbol))
    for code in codes:
        if found.get(code) and clock() <= ENTRY_HARD_STOP:
            pe[code] = book(quote(groww, groww.SEGMENT_FNO, found[code]["pe"]))

    # Futures margins after the quotes, outside the time-critical window.
    margins = {}
    for code in codes:
        for _, symbol, lot in (found.get(code) or {}).get("futures", []):
            check_stop()
            ask = fut.get(symbol, {}).get("ask")
            if ask:
                margins[symbol] = margin(groww, symbol, lot, ask)

    exit_day = next_trading_day(today)
    new_rows, skipped = [], []
    for p in picks:
        code, info = p["symbol"], found.get(p["symbol"])
        call = ce.get(code) or {}
        if not info or not call.get("ask"):
            skipped.append(f"{p['strategy_id']} {code}")
            continue  # a pick without a traded premium is not written
        lot = info["lot"]
        notes = [f"Auto entry (best ask at {call['time']} IST, bid {call.get('bid')})",
                 f"Stock selection price as of {p[sel.SELECTION_PRICE_AS_OF]} IST"]
        is_regime = bool(p.get("regime_rank"))
        if is_regime:
            notes.append(f"Regime rank {p['regime_rank']}, score {float(p['regime_score']):.2f}, "
                         f"relative volume {float(p['regime_relative_volume']):.2f}x, "
                         f"close strength {float(p['regime_close_strength']):.2f}, "
                         f"20-session relative return {float(p['regime_relative_strength_20d']):+.2%}")
        if p["stop_loss"] == "No":
            notes.append("No SL: held to 10:00 AM")
        if int(p["lot_size"]) != lot:
            notes.append(f"lot size changed from {p['lot_size']} at selection")
        put = pe.get(code) or {}
        row = {
            "Entry date": str(today), "Exit date": str(exit_day),
            "Company name": p["company"], "NSE trade code": code,
            "Strategy": p["strategy"], "Universe": p["universe"],
            "Day change at stock check": p["day_change"],
            "30-day momentum %": p["momentum"], "Lot size": lot,
            "Option type": "CE", "ATM CE strike (traded)": info["strike"],
            "Option expiry": info["expiry"],
            "ATM CE entry premium (3:25 PM)": call["ask"],
            "Investment per lot (₹, ATM CE entry premium × lot size)":
                call["ask"] * lot,
            "Entry bid-ask spread %": spread(call),
            "Lots fillable at best ask (entry)": lots(call.get("ask_qty"), lot),
            "Stock price at entry (3:25 PM)": stock[code].get("ltp"),
            "Passes momentum filter": p.get("uses_momentum_filter") or ("Not applied" if is_regime else "Yes"),
            "Passes lot size limit": "Yes",
            "Expiry window clear": "Yes" if clear else "No",
            "ATM PE strike": info["strike"],
            "ATM PE buy premium (3:25 PM)": put.get("ask"),
            "Entry best bid, ATM CE (₹)": call.get("bid"),
            "Entry best-ask qty": call.get("ask_qty"),
            "Entry ask qty, top 5 levels": call.get("ask5"),
            "Entry best-bid qty": call.get("bid_qty"),
            "Entry day volume (Groww)": call.get("volume"),
            "Entry open interest": call.get("oi"),
            "Trade key": f"{today}|{code}|{p['strategy_id']}",
            "Strategy ID": p["strategy_id"],
            "Stop-loss applied": p["stop_loss"],
            TRAILING_STOP_APPLIED: p.get("trailing_stop_loss") or "Yes",
            "Strategy details": p.get("strategy_details", ""),
            "Universe priority": p["universe_priority"],
            "Momentum rank": p["momentum_rank"],
            "Momentum reference date": p["old_date"],
            "Momentum reference close": p["old_close"],
            "Previous close (entry day)": p["prev_close"],
            "Selection time (3:20 PM)": p["entry_timestamp"],
            "Entry quote time": call["time"],
            "EMA 12": p["ema_12"], "EMA 26": p["ema_26"], "MACD": p["macd"],
            "MACD signal": p["signal"], "MACD histogram": p["histogram"],
            "Previous MACD": p["prev_macd"],
            "Previous signal": p["prev_signal"],
            "Previous histogram": p["prev_histogram"],
            "Histogram change": p["histogram_change"],
            "MACD above zero": p["A"], "MACD above signal": p["B"],
            "Strengthening momentum": p["C"], "Fresh bullish crossover": p["D"],
            "Bullish crossover above zero": p["E"],
            "Strong bullish MACD": p["F"],
            "ATM CE trading symbol": info["ce"],
            "ATM PE trading symbol": info["pe"],
            "Stop-loss level (₹)": stop_loss_level(call["ask"]) if p["stop_loss"] == "Yes" else None,
        }
        for label, (expiry, symbol, fut_lot) in zip(("Near", "Next", "Far"),
                                                    info["futures"]):
            row[f"{label} FUT expiry"] = expiry
            row[f"{label} FUT symbol"] = symbol
            row[f"{label} FUT entry (3:25 PM)"] = fut.get(symbol, {}).get("ask")
            row[f"{label} FUT margin per lot (₹)"] = margins.get(symbol)
            row["FUT lot size"] = fut_lot
            if not row[f"{label} FUT entry (3:25 PM)"]:
                notes.append(f"futures quote missing: {symbol}")
            elif margins.get(symbol) is None:
                notes.append(f"futures margin unavailable: {symbol}")
        if not put.get("ask"):
            notes.append(f"comparison quote missing: {info['pe']}")
        row["Notes"] = "; ".join(notes)
        new_rows.append(row)

    write_log(log_rows + new_rows)
    show_entries(today, picks, new_rows, "No fill | Missing contract or CE ask")
    sel.log(f"entered {len(new_rows)} rows; skipped (no CE ask): {skipped}")


# ----- Command: exit -----
def watch_option_exits(groww, feed, today, state, save, track, *, stop_contracts):
    """Apply the opening bid and LTP stop rules to the first observed crossing."""
    start = datetime.fromisoformat(f"{today}T{EXIT_START}").replace(tzinfo=sel.IST)
    end = datetime.fromisoformat(f"{today}T{EXIT_TIME}").replace(tzinfo=sel.IST)
    books, last_ltp = {}, {}
    observed = set()
    after_ten = []
    ltp_targets = deque(sorted(state))
    quote_targets = deque(sorted(state))

    def fill(symbol, bid_book, stamp, source):
        hit = state[symbol]["hit"]
        hit.update(price=bid_book["bid"], time=stamp.strftime("%H:%M:%S"),
                   book=bid_book, fill_at=stamp.isoformat())
        if source == "REST fallback":
            hit["note"] = "Stop exit bid from REST fallback"
        elif stamp > datetime.fromisoformat(hit["trigger_at"]):
            hit["note"] = "First streamed bid after the stop trigger"
        save()
        sel.log(f"Stop exit bid recorded for {symbol}: INR {hit['price']:,.2f} | {hit['reason']}",
                terminal=symbol in stop_contracts)

    def trigger(s, stamp, ltp, reason, source):
        s["hit"] = {"price": None, "time": stamp.strftime("%H:%M:%S"),
                    "trigger_at": stamp.isoformat(), "ltp": ltp,
                    "reason": reason, "trigger_source": source}
        save()

    def observe_book(symbol, stamp, bid_book, source):
        s = state[symbol]
        bid = bid_book.get("bid")
        if not bid:
            return
        observed.add(symbol)
        if s["open_bid"] is None:
            s["open_bid"], s["open_time"] = bid, stamp.strftime("%H:%M:%S")
            if s["hit"] is None and bid <= s["sl"]:
                trigger(s, stamp, bid_book.get("ltp"), "Early exit (gap down)", source)
            save()
        hit = s["hit"]
        if hit and hit["price"] is None and stamp >= datetime.fromisoformat(hit["trigger_at"]):
            fill(symbol, bid_book, stamp, source)

    def observe_ltp(symbol, stamp, ltp, source):
        if not ltp or not math.isfinite(ltp) or ltp <= 0:
            return
        observed.add(symbol)
        track(symbol, ltp)
        s = state[symbol]
        if s["hit"] is not None or ltp > s["sl"]:
            return
        trigger(s, stamp, ltp, "Stop loss hit", source)
        if source == "stream" and symbol in books:
            book_stamp, bid_book = books[symbol]
            age = (stamp - book_stamp).total_seconds()
            if bid_book["bid"] and 0 <= age <= MAX_BOOK_AGE:
                fill(symbol, bid_book, stamp, source)

    def receive(event):
        symbol, stamp, kind, payload = event
        if stamp >= end:
            if kind == "depth":
                after_ten.append(event)
            return
        if symbol not in state or stamp < start:
            return
        age = (sel.now() - stamp).total_seconds()
        if not 0 <= age <= (MAX_BOOK_AGE if kind == "depth" else FEED_SILENCE):
            return
        if kind == "depth":
            if symbol not in books or stamp >= books[symbol][0]:
                payload = depth_book(payload)
                books[symbol] = (stamp, payload)
                observe_book(symbol, stamp, payload, "stream")
        elif symbol not in last_ltp or stamp >= last_ltp[symbol]:
            last_ltp[symbol] = stamp
            state[symbol]["last_feed_ltp_at"] = stamp.isoformat()
            state[symbol]["feed_ltp_status"] = "fresh"
            observe_ltp(symbol, stamp, payload, "stream")

    def drain():
        for _ in range(feed.events.qsize()):
            try:
                receive(feed.events.get_nowait())
            except Empty:
                return

    def fallback_targets(targets, count, eligible):
        selected = []
        for _ in range(len(targets)):
            symbol = targets[0]
            targets.rotate(-1)
            if eligible(symbol):
                selected.append(symbol)
                if len(selected) == count:
                    break
        return selected

    wait_until(EXIT_START)
    for s in state.values():
        s.setdefault("morning_watch_started_at", clock())
    sel.log(f"Morning stop-loss watch started for {len(state)} CE/PE contracts; cutoff 10:00 IST")
    next_poll = time.monotonic()
    next_status = next_poll
    while sel.now() < end:
        check_stop()
        try:
            receive(feed.events.get(timeout=0.25))
        except Empty:
            pass
        if time.monotonic() < next_poll:
            continue
        drain()
        current = sel.now()
        if current >= end:
            break
        readings = feed.prices(state, max_age=FEED_SILENCE, as_of=current)
        for symbol, reading in readings.items():
            state[symbol]["feed_ltp_status"] = reading.status
            if reading.stamp is not None:
                state[symbol]["last_feed_ltp_at"] = reading.stamp.isoformat()
        warm = (current - start).total_seconds() >= FEED_SILENCE
        rest_ltp = fallback_targets(ltp_targets, 50, lambda s: warm and readings[s].status != "fresh")
        prices = {}
        if rest_ltp:
            prices = option_ltps(groww, rest_ltp, background=True)
            stamp = sel.now()
            drain()
            if stamp < end:
                latest = feed.prices(rest_ltp, max_age=FEED_SILENCE, as_of=stamp)
                for symbol in rest_ltp:
                    # Let the opening quote apply the gap rule first.
                    if prices.get(symbol) and state[symbol]["open_bid"] is not None and latest[symbol].status != "fresh":
                        state[symbol]["rest_fallback"] = True
                        observe_ltp(symbol, stamp, prices[symbol], "REST fallback")

        def needs_book(symbol):
            s = state[symbol]
            return ((s["hit"] and s["hit"]["price"] is None)
                    or (s["open_bid"] is None and warm))

        for symbol in fallback_targets(quote_targets, 1, needs_book):
            if sel.now() >= end:
                break
            s = state[symbol]
            bid_book = book(quote(groww, groww.SEGMENT_FNO, symbol, 1, timeout=2, background=True))
            stamp = sel.now()
            drain()
            if stamp < end and bid_book:
                s["rest_fallback"] = True
                observe_book(symbol, stamp, bid_book, "REST fallback")
                if feed.prices([symbol], max_age=FEED_SILENCE, as_of=stamp)[symbol].status != "fresh":
                    observe_ltp(symbol, stamp, bid_book.get("ltp") or prices.get(symbol),
                                "REST fallback")
                if s["hit"] and s["hit"]["price"] is None and bid_book.get("bid"):
                    fill(symbol, bid_book, stamp, "REST fallback")
        save()
        if time.monotonic() >= next_status:
            filled = sum(s["hit"] is not None and s["hit"]["price"] is not None
                         for s in state.values())
            waiting = sum(s["hit"] is not None and s["hit"]["price"] is None
                          for s in state.values())
            sel.log(f"Morning watch: {len(state) - filled - waiting} contracts with no stop observed, "
                    f"{filled} stop exits, {waiting} stops waiting for a bid; "
                    f"market data seen for {len(observed)}/{len(state)}, "
                    f"LTP missing for {sum(r.status == 'missing' for r in readings.values())}, "
                    f"stale for {sum(r.status == 'stale' for r in readings.values())}, "
                    f"REST LTP checks for {len(rest_ltp)} contracts", terminal=False)
            next_status = time.monotonic() + EXIT_STATUS_SECONDS
        next_poll = time.monotonic() + POLL_SECONDS

    drain()
    save()
    return after_ten


def exit_trades(groww, comparison):
    today = sel.now().date()
    if not trading_day(today):
        raise SystemExit("Not a trading day")
    log_rows = read_log()
    due = due_rows(log_rows, today)
    pooled_due = [row for row in due if pooled.is_pooled(row)]
    legacy_due = [row for row in due if not pooled.is_pooled(row)]
    if not pooled_due:
        return legacy_exits(groww, comparison, today, log_rows, legacy_due)
    # The 10:00 depth read must not wait for the legacy REST confirmations.
    with ThreadPoolExecutor(max_workers=1) as worker:
        closing = worker.submit(pooled.exit_rows, groww, today, pooled_due)
        try:
            return legacy_exits(groww, comparison, today, log_rows, legacy_due)
        finally:
            closed = closing.result()
            by_key = {row["Trade key"]: row for row in closed}
            write_log([by_key.get(row.get("Trade key"), row) for row in read_log()])
            show_exits(today, closed, updated=True)


def legacy_exits(groww, comparison, today, log_rows, due):
    sel.log(f"Collected {len(due)} open paper-trade rows due for exit from trade_log.csv")
    if not due:
        start_trailing(groww, today, comparison, log_rows)
        return
    table = sel.instruments(groww, today)
    future = session_future(table, today)
    symbols = {row["ATM CE trading symbol"] for row in due}
    symbols.update(row["ATM PE trading symbol"] for row in due
                   if row["ATM PE buy premium (3:25 PM)"])
    start = datetime.fromisoformat(f"{today}T{EXIT_START}").replace(tzinfo=sel.IST)
    feed = watch_options(groww, today, symbols, since=start, table=table) if clock() < EXIT_TIME else None
    try:
        if clock() < EXIT_START:
            sel.log(f"Waiting for the 09:15 IST stop-loss watch on {len(symbols)} CE/PE contracts")
        elif clock() < EXIT_TIME:
            sel.log(f"Starting the morning watch at {clock()} IST; earlier ticks are unavailable")
        else:
            sel.log("Started after 10:00 IST; checking saved morning stops before collecting exit quotes")
        wait_until(EXIT_START)
        for attempt in range(3):
            if session_confirmed(groww, today, future, fresh=clock() < EXIT_HARD_STOP):
                break
            if attempt < 2 and clock() < EXIT_TIME:
                wait_or_stop(3)
        else:
            sel.log(f"{today}: NSE cash and F&O session unconfirmed; exits remain open")
            return False
        return settle_exits(groww, today, log_rows, due, feed, comparison)
    finally:
        if feed is not None and comparison.feed is not feed:
            feed.close()


def settle_exits(groww, today, log_rows, due, feed, comparison):
    """Resolve any earlier due date before applying today's exit window."""
    attempted = list(due)
    history = []
    if any(r["Exit date"] < str(today) for r in due):
        for symbol in ("RELIANCE", "HDFCBANK"):
            check_stop()
            try:
                history.append(sel.daily_closes(groww, symbol, today))
            except Exception:
                history.append({})

    late = clock() >= EXIT_HARD_STOP
    history_unavailable = False
    changed = False
    for r in list(due):
        old = date.fromisoformat(r["Exit date"])
        day = old
        while day < today:
            if trading_day(day):
                if any(day in candles for candles in history):
                    break  # evidence of an actual trading day
                if not all(candles and min(candles) < day for candles in history):
                    break
            day += timedelta(days=1)
        if day < today and trading_day(day) and not any(day in candles for candles in history):
            # The history service couldn't establish what happened that day.
            history_unavailable = True
            due.remove(r)
            continue
        if day == today and old < today:
            r["Notes"] += f"; exit moved from {old} to {today}: no NSE session found"
            r["Exit date"] = str(today)
            changed = True
        if day < today or late:
            r["ATM CE exit reason"] = "Exit missed (no recorded exit)"
            r["Notes"] += f"; exit missed on {day}: no prices taken"
            due.remove(r)
            changed = True
    if not due:
        if changed:
            write_log(log_rows)
            show_exits(today, attempted, updated=True)
        if history_unavailable:
            sel.log("Earlier session history unavailable; unresolved exits remain open")
            return False
        return None

    # Entry premium of each option contract (identical on every row).
    entry_price = {}
    for r in due:
        entry_price[r["ATM CE trading symbol"]] = number(r["ATM CE entry premium (3:25 PM)"])
        if r["ATM PE buy premium (3:25 PM)"]:
            entry_price[r["ATM PE trading symbol"]] = number(r["ATM PE buy premium (3:25 PM)"])

    # Monitoring state survives a restart of this command.
    state_file = sel.OUT_DIR / f"exit_state_{today}.json"
    saved = json.loads(state_file.read_text()) if state_file.exists() else {}
    state = {}
    for symbol, price in entry_price.items():
        state[symbol] = saved.get(symbol, {"sl": stop_loss_level(price),
                                           "open_bid": None, "hit": None,
                                           "max": None, "min": None})

    def save():
        temp = state_file.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=1))
        os.replace(temp, state_file)

    def track(symbol, ltp):
        s = state[symbol]
        if ltp:
            s["max"] = ltp if s["max"] is None else max(s["max"], ltp)
            s["min"] = ltp if s["min"] is None else min(s["min"], ltp)

    if feed is not None:
        stop_contracts = {row["ATM CE trading symbol"] for row in due if row["Stop-loss applied"] == "Yes"}
        stop_contracts.update(row["ATM PE trading symbol"] for row in due
                              if row["Stop-loss applied"] == "Yes" and row["ATM PE buy premium (3:25 PM)"])
        buffered = watch_option_exits(groww, feed, today, state, save, track, stop_contracts=stop_contracts)
    else:
        missed_watch = 0
        for s in state.values():
            if "morning_watch_started_at" not in s and not (s["open_bid"] or s["hit"]):
                s["morning_watch_missed"] = True
                missed_watch += 1
        if missed_watch:
            sel.log(f"09:15–10:00 IST stop-loss watch missed for {missed_watch}/{len(state)} contracts")
        buffered = []
    candidates = [row for row in due if row["Stop-loss applied"] != "Yes" or
                  not state[row["ATM CE trading symbol"]]["hit"]]
    start_trailing(groww, today, comparison, log_rows, candidates, feed, buffered)

    # 10:00 quotes: every option (stopped ones too, for outcome B), then
    # futures, then stocks. Allowed until the 10:10 hard stop.
    wait_until(EXIT_TIME)
    sel.log(f"Collecting 10:00 IST exit quotes for {len(due)} paper-trade rows")
    final, fut, stock = {}, {}, {}
    for symbol in state:
        if clock() < EXIT_HARD_STOP:
            final[symbol] = book(quote(groww, groww.SEGMENT_FNO, symbol))
            track(symbol, final[symbol].get("ltp"))
    for r in due:
        for label in ("Near", "Next", "Far"):
            symbol = r.get(f"{label} FUT symbol")
            if symbol and r.get(f"{label} FUT entry (3:25 PM)") and \
                    symbol not in fut and clock() < EXIT_HARD_STOP:
                fut[symbol] = book(quote(groww, groww.SEGMENT_FNO, symbol))
    for code in {r["NSE trade code"] for r in due}:
        if clock() < EXIT_HARD_STOP:
            stock[code] = book(quote(groww, groww.SEGMENT_CASH, code))
    save()

    # Historical lookups wait until the opening watch and the 10:00 quotes are done.
    close = {}
    for code in {r["NSE trade code"] for r in due}:
        check_stop()
        entry_day = date.fromisoformat(min(r["Entry date"] for r in due
                                           if r["NSE trade code"] == code))
        try:
            closes = sel.daily_closes(groww, code, entry_day + timedelta(days=1))
            close[code] = closes.get(entry_day)
        except Exception:
            close[code] = None

    for r in due:
        update_row(r, state, final, fut, stock, close)
    write_log(log_rows)
    show_exits(today, attempted, updated=True)
    return False if history_unavailable else None


def open_rows(rows):
    return [row for row in rows if row.get("ATM CE entry premium (3:25 PM)")
            and not row.get("ATM CE exit reason")]


def due_rows(rows, today):
    """Entered trades without an exit reason whose exit date has come."""
    return [row for row in open_rows(rows) if row["Exit date"] <= str(today)]


def start_trailing(groww, today, comparison, rows, candidates=(), feed=None, buffered=()):
    """Watch calls held to 10:00, including regular exits saved before a restart."""
    if not trailing.START <= clock() < trailing.END or comparison.active:
        return
    eligible = [r for r in rows if r["Exit date"] == str(today)
                and r["ATM CE exit reason"] == "Time exit 10:00 AM"]
    eligible.extend(candidates)
    # Rows saved before strategy wrappers used the comparison by default.
    eligible = [r for r in eligible if r.get(TRAILING_STOP_APPLIED) != "No"]
    if not eligible:
        return
    trade_keys = {r["Trade key"]: r["ATM CE trading symbol"] for r in eligible}
    entries = {r["ATM CE trading symbol"]: number(r["ATM CE entry premium (3:25 PM)"])
               for r in eligible}

    def rest_bid(symbol):
        response = request_quote(groww, groww.SEGMENT_FNO, symbol, timeout=2, background=True)
        return book(response) if response else None

    try:
        start = datetime.fromisoformat(f"{today}T{trailing.START}").replace(tzinfo=sel.IST)
        comparison.start(today, feed, buffered, entries, trade_keys,
                         make_feed=lambda: watch_options(groww, today, entries, since=start), rest_bid=rest_bid)
    except Exception as error:
        sel.log(f"Trailing comparison could not start ({type(error).__name__}): {error}")


def publish_trailing_results(today, rows):
    """Write the comparison return only for rows with a normal 10 AM exit."""
    path = trailing.result_path(today)
    if not path.exists():
        return False
    saved = json.loads(path.read_text(encoding="utf-8"))
    changed = 0
    for row in rows:
        if row.get("ATM CE exit reason") != "Time exit 10:00 AM":
            continue
        symbol = saved["trade_keys"].get(row["Trade key"])
        bid = saved["contracts"].get(symbol, {}).get("exit_bid")
        if bid is None:
            continue
        _, net_return = net_result(number(row["ATM CE entry premium (3:25 PM)"]),
                                   bid, int(row["Lot size"]))
        if row.get(trailing.COLUMN) != csv_value(trailing.COLUMN, net_return):
            row[trailing.COLUMN] = net_return
            changed += 1
    if changed:
        write_log(rows)
        sel.log(f"trailing comparison: updated {changed} rows in trade_log.csv")
    return bool(changed)


def option_exit(row, symbol, state, final):
    """(exit price, reason, time, note) for one option on one row."""
    s = state.get(symbol, {})
    if row["Stop-loss applied"] == "Yes" and s.get("hit"):
        hit = s["hit"]
        if hit["price"] is None:
            return None, "Stop triggered, bid unavailable", None, f"No stop exit bid for {symbol}"
        return hit["price"], hit["reason"], hit["time"], hit.get("note")
    last = final.get(symbol) or {}
    if last.get("bid") is None:
        return None, None, None, f"exit price unavailable: {symbol}"
    note = None
    if last["time"] > EXIT_TIME[:5] + ":59":
        note = f"delayed quote at {last['time']} IST (within 10:10 grace)"
    return last["bid"], "Time exit 10:00 AM", last["time"], note


def update_row(r, state, final, fut, stock, close):
    lot = int(r["Lot size"])
    buy = number(r["ATM CE entry premium (3:25 PM)"])
    ce_symbol = r["ATM CE trading symbol"]
    notes = [r["Notes"]]

    # Actual outcome (C): stop-loss / gap exit or the 10:00 best bid.
    sell, reason, when, note = option_exit(r, ce_symbol, state, final)
    s = state.get(ce_symbol, {})
    hit = s.get("hit") if r["Stop-loss applied"] == "Yes" else None
    notes.append(note)
    if sell is None:
        r["ATM CE exit reason"] = reason or "Exit price unavailable"
    if (s.get("open_time") or "") > "09:16:00":
        notes.append(f"opening bid first observed at {s['open_time']} IST")
    if s.get("morning_watch_missed"):
        notes.append("09:15–10:00 IST stop-loss watch missed on late start")
    elif s.get("morning_watch_started_at", "") > "09:16:00":
        notes.append(f"stop-loss watch started at {s['morning_watch_started_at']} IST")
    if s.get("rest_fallback"):
        notes.append("REST snapshots used during option monitoring")
    if hit:
        trigger_at = hit.get("trigger_at")
        r["Stop-loss trigger time"] = datetime.fromisoformat(trigger_at).strftime(
            "%H:%M:%S") if trigger_at else hit["time"]
        r["Stop-loss trigger LTP (₹)"] = hit.get("ltp")
        if hit.get("trigger_source") == "REST fallback":
            notes.append("Stop triggered on a REST snapshot")
    if sell is not None:
        r["ATM CE exit premium (10:00 AM)"] = sell
        r["ATM CE exit reason"] = reason
        r["Exit quote time"] = when
        gross = (sell - buy) * lot
        r["ATM CE P&L per lot (₹, on premium)"] = gross
        parts = charges(buy, sell, lot)
        r.update(parts)
        net = gross - parts["Total charges per lot (₹)"]
        r["Net P&L per lot after charges (₹)"] = net
        r["ATM CE premium return %"] = (sell - buy) / buy
        r["Net return % after charges"] = net / (buy * lot)
    # Use the depth that supplied the paper exit bid.
    last = final.get(ce_symbol) or {}
    exit_book = (hit.get("book") or {}) if hit else last
    if sell is not None and exit_book.get("bid"):
        r["Exit best ask, ATM CE (₹)"] = exit_book.get("ask")
        r["Exit best-bid qty"] = exit_book.get("bid_qty")
        r["Exit bid qty, top 5 levels"] = exit_book.get("bid5")
        r["Exit best-ask qty"] = exit_book.get("ask_qty")
        r["Exit day volume (Groww)"] = exit_book.get("volume")
        r["Exit open interest"] = exit_book.get("oi")
        r["Exit bid-ask spread %"] = spread(exit_book)
        r["Lots fillable at best bid (exit)"] = lots(exit_book.get("bid_qty"), lot)

    # Outcomes A (sell at the 9:15 opening bid) and B (10:00, no stop-loss).
    r["ATM CE opening bid (9:15 AM)"] = s.get("open_bid")
    r["ATM CE bid at 10:00 AM"] = last.get("bid")
    a = net_result(buy, s.get("open_bid"), lot)
    b = net_result(buy, last.get("bid"), lot)
    r["Outcome A: 9:15 exit net P&L per lot (₹)"] = a[0]
    r["Outcome A: 9:15 exit net return %"] = a[1]
    r["Outcome B: 10:00 exit, no SL, net P&L per lot (₹)"] = b[0]
    r["Outcome B: 10:00 exit, no SL, net return %"] = b[1]
    r["ATM CE max premium 9:15-10:00 (₹)"] = s.get("max")
    r["ATM CE min premium 9:15-10:00 (₹)"] = s.get("min")
    if s.get("max") is not None:
        r["Max favourable excursion %"] = s["max"] / buy - 1
        r["Max adverse excursion %"] = s["min"] / buy - 1

    # Comparison ATM PE, on its own premium and the row's exit rules.
    pe_buy = number(r["ATM PE buy premium (3:25 PM)"])
    if pe_buy:
        pe_sell, pe_reason, _, pe_note = option_exit(
            r, r["ATM PE trading symbol"], state, final)
        notes.append(pe_note)
        r["ATM PE exit reason"] = pe_reason
        if pe_sell is not None:
            r["ATM PE sell premium (exit)"] = pe_sell
            pe_gross = (pe_sell - pe_buy) * lot
            pe_charges = charges(pe_buy, pe_sell, lot)["Total charges per lot (₹)"]
            pe_net = pe_gross - pe_charges
            r["ATM PE P&L per lot (₹)"] = pe_gross
            r["ATM PE return %"] = (pe_sell - pe_buy) / pe_buy
            r["ATM PE total charges per lot (₹)"] = pe_charges
            r["ATM PE net P&L per lot (₹)"] = pe_net
            r["ATM PE net return % after charges"] = pe_net / (pe_buy * lot)

    # Futures (R15): long, sold at the 10:00 best bid, no stop-loss.
    fut_lot = int(number(r["FUT lot size"]) or lot)
    for label in ("Near", "Next", "Far"):
        symbol = r.get(f"{label} FUT symbol")
        entry_fut = number(r.get(f"{label} FUT entry (3:25 PM)"))
        if symbol and entry_fut:
            bid = (fut.get(symbol) or {}).get("bid")
            if bid is None:
                notes.append(f"futures exit unavailable: {symbol}")
                continue
            r[f"{label} FUT exit (10:00 AM)"] = bid
            r[f"{label} FUT P&L per lot (₹)"] = (bid - entry_fut) * fut_lot

    # Stock price at exit and the opening gap against the entry-day close.
    code = r["NSE trade code"]
    shares = stock.get(code) or {}
    r["Stock price at exit next day (10:00 AM)"] = shares.get("ltp")
    r["Entry-day close"] = close.get(code)
    if shares.get("open") and close.get(code):
        r["Next-day open vs prev close"] = shares["open"] / close[code] - 1
    r["Notes"] = "; ".join(n for n in notes if n)
