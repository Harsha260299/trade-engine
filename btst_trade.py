"""BTST paper trading: 3:25 PM entry, 9:15-10:00 AM exit, Google Sheet sync.

Paper trading only. Uses read-only market data and Groww's margin
calculator; this file never places, modifies or cancels an order.

    python btst_trade.py         # AUTOMATIC: just click Run and leave it open
    python btst_trade.py check   # option quote test
    python btst_trade.py entry   # start 15:15-15:20 IST (runs selection too)
    python btst_trade.py exit    # start 09:05-09:14 IST, including the 11 AM comparison
    python btst_trade.py sync    # copy the trade log to the Google Sheet

Automatic mode runs every step at the right time and catches up when it is
started late: exit (9:05 AM, if trades are open) -> sync -> prepare -> entry
(3:15 PM) -> sync, then waits for the next trading day. Every trade is
appended to output/trade_log.csv, the local record. Type quit and press
Enter in the Windows terminal, or press Ctrl+C to stop the script.
"""
import csv
import json
import math
import os
import signal
import sys
import time
from collections import deque
from datetime import date, datetime, timedelta
from queue import Empty
from threading import Lock, Thread

import btst_select as sel
import btst_trailing as trailing
from btst_feed import OptionFeed

# ----- Settings (taken from the Rules tab of the existing log) -----
STOP_LOSS = 0.10              # R2 and R5: exit if premium falls 10% from entry
ENTRY_QUOTES = "15:25:00"     # R1: entry quotes from 3:25 PM
ENTRY_HARD_STOP = "15:29:45"  # no entry quote after this
EXIT_START = "09:15:00"       # stop-loss watch starts at the open
EXIT_TIME = "10:00:00"        # R1: time exit
EXIT_HARD_STOP = "10:10:00"   # delayed exit quotes allowed until this
POLL_SECONDS = 3              # gap between fallback REST checks
FEED_SILENCE = 10             # check REST after this many seconds without an LTP
MAX_BOOK_AGE = 5              # oldest streamed bid usable at an LTP trigger
EXIT_STATUS_SECONDS = 30
CASH_AUCTION_START = "15:15:00"
CASH_AUCTION_MATCHING = "15:30:00"
CASH_AUCTION_V2 = date(2026, 12, 7)  # NSE/CMTR/77754
BLOCK_EXPIRY_WINDOW = True    # R7: no entry on expiry day + next 3 trading days
EXPIRY_WINDOW_DAYS = 4

# Groww NSE equity option charges, checked 3 Dec 2026.
# https://groww.in/pricing/futures-and-options
BROKERAGE_PER_ORDER = 20
STT_SELL = 0.0015
NSE_TXN = 0.0003503
SEBI = 0.000001
IPFT = 0.000005
STAMP_BUY = 0.00003
GST = 0.18

LOG_FILE = sel.OUT_DIR / "trade_log.csv"
SHEET_TAB = "Local Log"  # never the production "Log" tab

# Column names copied from the existing Log tab, in the same order.
SHEET_COLUMNS = [
    "Entry date", "Exit date", "Company name", "NSE trade code", "Strategy",
    "Universe", "Day change at stock check", "30-day momentum %", "Lot size",
    "Option type", "ATM CE strike (traded)", "Option expiry",
    "ATM CE entry premium (3:25 PM)", "ATM CE exit premium (10:00 AM)",
    "ATM CE exit reason",
    "Investment per lot (₹, ATM CE entry premium × lot size)",
    "ATM CE P&L per lot (₹, on premium)", "Brokerage per lot (₹, buy + sell)",
    "STT per lot (₹)", "NSE transaction charges per lot (₹)",
    "SEBI turnover charges per lot (₹)", "IPFT per lot (₹)",
    "Stamp duty per lot (₹)", "GST per lot (₹)", "Total charges per lot (₹)",
    "Net P&L per lot after charges (₹)", "ATM CE premium return %",
    "Net return % after charges", "Entry bid-ask spread %",
    "Lots fillable at best ask (entry)", "Exit bid-ask spread %",
    "Lots fillable at best bid (exit)", "Stock price at entry (3:25 PM)",
    "Stock price at exit next day (10:00 AM)", "Next-day open vs prev close",
    "Passes momentum filter", "Passes lot size limit", "Expiry window clear",
    "Notes", "ATM PE strike", "ATM PE buy premium (3:25 PM)",
    "ATM PE sell premium (exit)", "ATM PE exit reason",
    "ATM PE P&L per lot (₹)", "ATM PE return %",
    "Near FUT expiry", "Near FUT entry (3:25 PM)", "Near FUT exit (10:00 AM)",
    "Near FUT P&L per lot (₹)", "Near FUT margin per lot (₹)",
    "Next FUT expiry", "Next FUT entry (3:25 PM)", "Next FUT exit (10:00 AM)",
    "Next FUT P&L per lot (₹)", "Next FUT margin per lot (₹)",
    "Far FUT expiry", "Far FUT entry (3:25 PM)", "Far FUT exit (10:00 AM)",
    "Far FUT P&L per lot (₹)", "Far FUT margin per lot (₹)",
    "Entry best bid, ATM CE (₹)", "Entry best-ask qty",
    "Entry ask qty, top 5 levels", "Entry best-bid qty",
    "Entry day volume (Groww)", "Entry open interest",
    "Exit best ask, ATM CE (₹)", "Exit best-bid qty",
    "Exit bid qty, top 5 levels", "Exit best-ask qty",
    "Exit day volume (Groww)", "Exit open interest",
]

# Added columns: identification, MACD values, stop-loss detail,
# exit outcomes and net results for the PE comparison.
EXTRA_COLUMNS = [
    "Trade key", "Strategy ID", "Stop-loss applied", "Universe priority",
    "Momentum rank", "Momentum reference date", "Momentum reference close",
    "Previous close (entry day)", "Selection time (3:20 PM)",
    "Entry quote time", "Entry-day close",
    "EMA 12", "EMA 26", "MACD", "MACD signal", "MACD histogram",
    "Previous MACD", "Previous signal", "Previous histogram",
    "Histogram change", "MACD above zero", "MACD above signal",
    "Strengthening momentum", "Fresh bullish crossover",
    "Bullish crossover above zero", "Strong bullish MACD",
    "ATM CE trading symbol", "ATM PE trading symbol",
    "Near FUT symbol", "Next FUT symbol", "Far FUT symbol", "FUT lot size",
    "Stop-loss level (₹)", "Stop-loss trigger time",
    "Stop-loss trigger LTP (₹)", "ATM CE opening bid (9:15 AM)",
    "ATM CE bid at 10:00 AM", "Exit quote time",
    "Outcome A: 9:15 exit net P&L per lot (₹)",
    "Outcome A: 9:15 exit net return %",
    "Outcome B: 10:00 exit, no SL, net P&L per lot (₹)",
    "Outcome B: 10:00 exit, no SL, net return %",
    "ATM CE max premium 9:15-10:00 (₹)", "ATM CE min premium 9:15-10:00 (₹)",
    "Max favourable excursion %", "Max adverse excursion %",
    "ATM PE total charges per lot (₹)", "ATM PE net P&L per lot (₹)",
    "ATM PE net return % after charges",
    trailing.COLUMN,
]
COLUMNS = SHEET_COLUMNS + EXTRA_COLUMNS

# Calculated as fractions (0.12); displayed as percentages in both logs.
PERCENT_COLUMNS = {
    "Day change at stock check", "30-day momentum %", "ATM CE premium return %",
    "Net return % after charges", "Entry bid-ask spread %",
    "Exit bid-ask spread %", "Next-day open vs prev close", "ATM PE return %",
    "ATM PE net return % after charges",
    "Outcome A: 9:15 exit net return %",
    "Outcome B: 10:00 exit, no SL, net return %",
    "Max favourable excursion %", "Max adverse excursion %",
    trailing.COLUMN,
}
STOP_REQUESTED = False


def request_stop(*_):
    global STOP_REQUESTED
    STOP_REQUESTED = True


def check_stop():
    if STOP_REQUESTED:
        raise KeyboardInterrupt


def wait_or_stop(seconds):
    deadline = time.monotonic() + seconds
    while True:
        check_stop()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.25))


# ----- Time and trading calendar -----
def clock():
    """Current IST time as HH:MM:SS, for comparisons with the settings."""
    return f"{sel.now():%H:%M:%S}"


def wait_until(hhmmss):
    check_stop()
    while clock() < hhmmss:
        wait_or_stop(0.5)


def trading_day(day):
    return day.weekday() < 5 and str(day) not in sel.HOLIDAYS


def next_trading_day(day):
    day += timedelta(days=1)
    while not trading_day(day):
        day += timedelta(days=1)
    return day


def monthly_expiry(year, month):
    """NSE stock F&O monthly expiry: last Tuesday, earlier if a holiday."""
    day = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
    while day.weekday() != 1:
        day -= timedelta(days=1)
    while not trading_day(day):
        day -= timedelta(days=1)
    return day


def expiry_window_clear(today):
    """R7: False on expiry day and the next 3 trading days."""
    for back in (0, 1):
        month = today.month - back
        year = today.year if month > 0 else today.year - 1
        expiry = monthly_expiry(year, month if month > 0 else 12)
        if expiry > today:
            continue
        days, day = 1, expiry
        while day < today:
            day = next_trading_day(day)
            days += 1
        if days <= EXPIRY_WINDOW_DAYS:
            return False, expiry
    return True, None


# ----- Rate-limited market data -----
class Limiter:
    """Keeps live-data calls under Groww's 10/second and 300/minute."""

    def __init__(self, per_second=7, per_minute=250):
        self.gap = 1 / per_second
        self.per_minute = per_minute
        self.calls = deque()
        self.lock = Lock()

    def acquire(self):
        with self.lock:
            t = time.monotonic()
            while self.calls and t - self.calls[0] > 60:
                self.calls.popleft()
            if len(self.calls) >= self.per_minute or (self.calls and t - self.calls[-1] < self.gap):
                return False
            self.calls.append(t)
            return True

    def wait(self):
        while True:
            check_stop()
            if self.acquire():
                return
            wait_or_stop(0.05)


LIMIT = Limiter()


def quote(groww, segment, symbol, attempts=3, timeout=None, *, background=False):
    """Live quote with market depth; None if it cannot be fetched."""
    def call():
        if background:
            if not LIMIT.acquire():
                return None
        else:
            LIMIT.wait()
        return groww.get_quote(exchange=groww.EXCHANGE_NSE, segment=segment,
                               trading_symbol=symbol, timeout=timeout)
    try:
        return sel.retry(call, f"quote {symbol}", attempts)
    except Exception:
        return None


def book(response):
    """Best bid/ask, depth totals and other fields from a quote."""
    if not response:
        return {}
    depth = response.get("depth") or {}
    buy = [l for l in depth.get("buy") or [] if l.get("price")]
    sell = [l for l in depth.get("sell") or [] if l.get("price")]
    ohlc = response.get("ohlc") or {}
    return {
        "bid": buy[0]["price"] if buy else None,
        "bid_qty": buy[0]["quantity"] if buy else None,
        "bid5": sum(l.get("quantity") or 0 for l in buy[:5]) if buy else None,
        "ask": sell[0]["price"] if sell else None,
        "ask_qty": sell[0]["quantity"] if sell else None,
        "ask5": sum(l.get("quantity") or 0 for l in sell[:5]) if sell else None,
        "ltp": response.get("last_price"),
        "open": ohlc.get("open", response.get("open")),
        "volume": response.get("volume"),
        "oi": response.get("open_interest"),
        "time": sel.now().strftime("%H:%M:%S"),
    }


def option_ltps(groww, symbols):
    """Last prices of option contracts in batches; quotes as a fallback."""
    prices = {}
    for start in range(0, len(symbols), 50):
        batch = symbols[start:start + 50]
        try:
            LIMIT.wait()
            response = groww.get_ltp(
                segment=groww.SEGMENT_FNO,
                exchange_trading_symbols=tuple(f"NSE_{s}" for s in batch))
            prices.update({k.split("_", 1)[1]: v
                           for k, v in response.items() if v})
        except Exception as error:
            sel.log(f"batch LTP failed ({error}); using single quotes")
            for symbol in batch:
                prices[symbol] = book(quote(groww, groww.SEGMENT_FNO,
                                            symbol, 1)).get("ltp")
    return prices


def session_future(table, today):
    """One liquid NSE future to confirm the derivatives session is trading."""
    futures = table[(table["exchange"] == "NSE") & (table["segment"] == "FNO")
                    & (table["underlying_symbol"] == "RELIANCE")
                    & (table["trading_symbol"].str.endswith("FUT", na=False))
                    & (table["expiry_date"].astype(str).str[:10] >= str(today))]
    if not futures.empty:
        return futures.sort_values("expiry_date").iloc[0]["trading_symbol"]
    return None


def trade_timestamp(response):
    """Read the exchange timestamp, rather than the REST request time."""
    raw = (response or {}).get("last_trade_time")
    try:
        epoch = float(raw)
        return datetime.fromtimestamp(epoch / 1000 if epoch > 1e11 else epoch, sel.IST)
    except (TypeError, ValueError, OverflowError, OSError):
        if isinstance(raw, str):
            try:
                stamp = datetime.fromisoformat(raw)
                return stamp.astimezone(sel.IST) if stamp.tzinfo else stamp.replace(tzinfo=sel.IST)
            except ValueError:
                pass
    return None


def session_confirmed(groww, today, future, *, fresh):
    """Confirm today's cash and derivatives trading from exchange timestamps."""
    if not future:
        return False
    since = datetime.fromisoformat(f"{today}T{EXIT_START}").replace(tzinfo=sel.IST)

    def traded(segment, symbol, *, cash=False):
        stamp = trade_timestamp(quote(groww, segment, symbol, attempts=1, timeout=4))
        observed = sel.now()
        reference = observed
        if (cash and today < CASH_AUCTION_V2
                and CASH_AUCTION_START <= f"{observed:%H:%M:%S}" < CASH_AUCTION_MATCHING):
            # CAS 1.0 stops continuous cash trading for these F&O stocks
            # at 15:15. Futures still trade, so their quote must stay fresh.
            reference = datetime.fromisoformat(f"{today}T{CASH_AUCTION_START}").replace(tzinfo=sel.IST)
        earliest = max(since, reference - timedelta(seconds=90)) if fresh else since
        if stamp is not None and earliest <= stamp <= observed + timedelta(seconds=2):
            return True
        stamp_label = stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp is not None else "unavailable"
        sel.log(f"Session check {segment} {symbol}: last trade {stamp_label} IST, "
                f"needed at or after {earliest:%Y-%m-%d %H:%M:%S} IST")
        return False

    return (traded(groww.SEGMENT_CASH, "RELIANCE", cash=True)
            or traded(groww.SEGMENT_CASH, "HDFCBANK", cash=True)) \
        and traded(groww.SEGMENT_FNO, future)


# ----- Calculations -----
def round_half_up(value, places=2):
    factor = 10 ** places
    return math.floor(value * factor + 0.5) / factor


def charges(buy, sell, lot, *, lots_traded=1, executed_orders=2):
    """Calculate NSE CE/PE charges on the whole trade and report per lot.

    Paper trades use one lot and one order on each side. For multiple lots,
    supply the traded lot count and the total number of executed orders.
    """
    if lot < 1 or lots_traded < 1 or executed_orders < 2:
        raise ValueError("A round trip needs a positive lot size and count and at least two orders")
    quantity = lot * lots_traded
    buy_turnover = buy * quantity
    sell_turnover = sell * quantity
    total_turnover = buy_turnover + sell_turnover
    brokerage = executed_orders * BROKERAGE_PER_ORDER
    nse = total_turnover * NSE_TXN
    sebi = total_turnover * SEBI
    ipft = total_turnover * IPFT
    parts = {
        "Brokerage per lot (₹, buy + sell)": brokerage,
        "STT per lot (₹)": sell_turnover * STT_SELL,
        "NSE transaction charges per lot (₹)": nse,
        "SEBI turnover charges per lot (₹)": sebi,
        "IPFT per lot (₹)": ipft,
        "Stamp duty per lot (₹)": buy_turnover * STAMP_BUY,
        "GST per lot (₹)": GST * (brokerage + nse + sebi + ipft),
    }
    parts["Total charges per lot (₹)"] = sum(parts.values())
    return {column: amount / lots_traded for column, amount in parts.items()}


def net_result(buy, sell, lot):
    """(net P&L per lot, net return) or (None, None) without a price."""
    if buy is None or sell is None:
        return None, None
    net = (sell - buy) * lot - charges(buy, sell, lot)["Total charges per lot (₹)"]
    return net, net / (buy * lot)


def spread(entry):
    """Bid-ask spread as a share of the mid price."""
    if entry.get("bid") and entry.get("ask"):
        return (entry["ask"] - entry["bid"]) / ((entry["ask"] + entry["bid"]) / 2)
    return None


def lots(quantity, lot):
    return quantity // lot if quantity and lot else None


# ----- Trade log file -----
def percent_fraction(value):
    """Read either the original fractional value or a CSV percentage."""
    if isinstance(value, str) and value.strip().endswith("%"):
        return float(value.strip()[:-1]) / 100
    return float(value)


def csv_value(column, value):
    if column in PERCENT_COLUMNS and value not in (None, ""):
        return f"{percent_fraction(value):.2%}"
    return round(value, 4) if isinstance(value, float) else value


def read_log():
    if not LOG_FILE.exists():
        return []
    with open(LOG_FILE, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_log(rows):
    """Write the whole log through a temporary file so a crash cannot
    leave it half written."""
    sel.OUT_DIR.mkdir(exist_ok=True)
    temp = LOG_FILE.with_suffix(".tmp")
    with open(temp, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS,
                                extrasaction="ignore")
        writer.writeheader()
        writer.writerows({k: csv_value(k, v)
                          for k, v in row.items()} for row in rows)
    os.replace(temp, LOG_FILE)


def number(value):
    return None if value in (None, "") else float(value)


# ----- Contracts -----
def contracts(table, code, spot, today):
    """ATM CE and PE (nearest monthly expiry) and three futures."""
    fno = table[(table["exchange"] == "NSE") & (table["segment"] == "FNO")
                & (table["underlying_symbol"] == code)]
    later = fno[fno["expiry_date"].astype(str).str[:10] > str(today)]
    options = later[later["instrument_type"].isin(["CE", "PE"])]
    if options.empty:
        return None
    expiry = min(options["expiry_date"].astype(str).str[:10])
    month = options[options["expiry_date"].astype(str).str[:10] == expiry]
    strikes = sorted(set(month["strike_price"].astype(float)))
    # ATM = listed strike nearest the spot; on an exact tie the lower strike.
    strike = min(strikes, key=lambda k: (abs(k - spot), k))
    at = month[month["strike_price"].astype(float) == strike]
    pick = {t: at[at["instrument_type"] == t].iloc[0] for t in ("CE", "PE")}
    futures = later[(later["instrument_type"] == "FUT")
                    | later["trading_symbol"].str.endswith("FUT", na=False)]
    futures = futures.sort_values("expiry_date").head(3)
    return {
        "expiry": expiry, "strike": strike,
        "ce": pick["CE"]["trading_symbol"], "pe": pick["PE"]["trading_symbol"],
        "lot": int(pick["CE"]["lot_size"]),
        "futures": [(str(r.expiry_date)[:10], r.trading_symbol, int(r.lot_size))
                    for r in futures.itertuples()],
    }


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
            segment=groww.SEGMENT_FNO, orders=[order]), f"margin {symbol}", 2)
        return response.get("total_requirement")
    except Exception:
        return None


# ----- Command: check -----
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
def entry(groww):
    today = sel.now().date()
    if not trading_day(today):
        raise SystemExit("Not a trading day")
    log_rows = read_log()
    if any(r["Entry date"] == str(today) for r in log_rows):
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
            sel.log("Entry setup ready; stock selection starts at 15:20 IST using 15:00 IST prices")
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
            "Passes momentum filter": "Not applied" if is_regime else "Yes",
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
            "Stop-loss level (₹)": round_half_up((1 - STOP_LOSS) * call["ask"])
            if p["stop_loss"] == "Yes" else None,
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
    sel.log(f"entered {len(new_rows)} rows; skipped (no CE ask): {skipped}")


# ----- Command: exit -----
def watch_option_exits(groww, feed, today, state, save, track):
    """Apply the opening bid and LTP stop rules to the first observed crossing."""
    start = datetime.fromisoformat(f"{today}T{EXIT_START}").replace(tzinfo=sel.IST)
    end = datetime.fromisoformat(f"{today}T{EXIT_TIME}").replace(tzinfo=sel.IST)
    books, last_ltp = {}, {}
    observed = set()
    after_ten = []

    def fill(s, bid_book, stamp, source):
        hit = s["hit"]
        hit.update(price=bid_book["bid"], time=stamp.strftime("%H:%M:%S"),
                   book=bid_book, fill_at=stamp.isoformat())
        if source == "REST fallback":
            hit["note"] = "Stop exit bid from REST fallback"
        elif stamp > datetime.fromisoformat(hit["trigger_at"]):
            hit["note"] = "First streamed bid after the stop trigger"
        save()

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
            fill(s, bid_book, stamp, source)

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
                fill(s, bid_book, stamp, source)

    def receive(event):
        symbol, stamp, kind, payload = event
        if stamp >= end:
            if kind == "depth":
                after_ten.append(event)
            return
        if symbol not in state or stamp < start:
            return
        if kind == "depth":
            if symbol not in books or stamp >= books[symbol][0]:
                books[symbol] = (stamp, payload)
                observe_book(symbol, stamp, payload, "stream")
        elif symbol not in last_ltp or stamp >= last_ltp[symbol]:
            last_ltp[symbol] = stamp
            observe_ltp(symbol, stamp, payload, "stream")

    def drain():
        for _ in range(feed.events.qsize()):
            try:
                receive(feed.events.get_nowait())
            except Empty:
                return

    def needs_rest(symbol, stamp):
        return (not feed.connected or symbol not in feed.subscribed
                or (stamp - last_ltp.get(symbol, start)).total_seconds() >= FEED_SILENCE)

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
        rest_ltp = [symbol for symbol in state if needs_rest(symbol, current)]
        prices = {}
        if rest_ltp:
            prices = option_ltps(groww, rest_ltp)
            stamp = sel.now()
            drain()
            if stamp < end:
                for symbol in rest_ltp:
                    state[symbol]["rest_fallback"] = True
                    # Let the opening quote apply the gap rule first.
                    if state[symbol]["open_bid"] is not None and needs_rest(symbol, stamp):
                        observe_ltp(symbol, stamp, prices.get(symbol), "REST fallback")
        for symbol, s in state.items():
            if sel.now() >= end:
                break
            pending = s["hit"] and s["hit"]["price"] is None
            no_open = s["open_bid"] is None and (
                symbol in rest_ltp or (current - start).total_seconds() >= POLL_SECONDS)
            if not (pending or no_open):
                continue
            bid_book = book(quote(groww, groww.SEGMENT_FNO, symbol, 1))
            stamp = sel.now()
            drain()
            if stamp < end:
                s["rest_fallback"] = True
                observe_book(symbol, stamp, bid_book, "REST fallback")
                if needs_rest(symbol, stamp):
                    observe_ltp(symbol, stamp, bid_book.get("ltp") or prices.get(symbol),
                                "REST fallback")
                if s["hit"] and s["hit"]["price"] is None and bid_book.get("bid"):
                    fill(s, bid_book, stamp, "REST fallback")
        save()
        if time.monotonic() >= next_status:
            filled = sum(s["hit"] is not None and s["hit"]["price"] is not None
                         for s in state.values())
            waiting = sum(s["hit"] is not None and s["hit"]["price"] is None
                          for s in state.values())
            sel.log(f"Morning watch: {len(state) - filled - waiting} contracts with no stop observed, "
                    f"{filled} stop exits, {waiting} stops waiting for a bid; "
                    f"market data seen for {len(observed)}/{len(state)}, "
                    f"REST LTP checks for {len(rest_ltp)} contracts")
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
    sel.log(f"Collected {len(due)} open paper-trade rows due for exit from trade_log.csv")
    if not due:
        start_trailing(groww, today, comparison, log_rows)
        return
    future = session_future(sel.instruments(groww, today), today)
    symbols = {row["ATM CE trading symbol"] for row in due}
    symbols.update(row["ATM PE trading symbol"] for row in due
                   if row["ATM PE buy premium (3:25 PM)"])
    feed = OptionFeed(groww, today, symbols) if clock() < EXIT_TIME else None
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
        if history_unavailable:
            sel.log("Earlier session history unavailable; unresolved exits remain open")
            return False
        sel.log("Exit window missed; due trades marked as missed")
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
        state[symbol] = saved.get(symbol, {"sl": round_half_up((1 - STOP_LOSS) * price),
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
        buffered = watch_option_exits(groww, feed, today, state, save, track)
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
    sel.log(f"exited {sum(1 for r in due if r['ATM CE exit premium (10:00 AM)'])}"
            f" of {len(due)} rows")
    return False if history_unavailable else None


def due_rows(rows, today):
    """Entered trades without an exit reason whose exit date has come."""
    return [r for r in rows if not r["ATM CE exit reason"]
            and r["ATM CE entry premium (3:25 PM)"]
            and r["Exit date"] <= str(today)]


def start_trailing(groww, today, comparison, rows, candidates=(), feed=None, buffered=()):
    """Watch calls held to 10:00, including regular exits saved before a restart."""
    if not trailing.START <= clock() < trailing.END or comparison.active:
        return
    eligible = [r for r in rows if r["Exit date"] == str(today)
                and r["ATM CE exit reason"] == "Time exit 10:00 AM"]
    eligible.extend(candidates)
    if not eligible:
        return
    trade_keys = {r["Trade key"]: r["ATM CE trading symbol"] for r in eligible}
    entries = {r["ATM CE trading symbol"]: number(r["ATM CE entry premium (3:25 PM)"])
               for r in eligible}

    def rest_bid(symbol):
        response = quote(groww, groww.SEGMENT_FNO, symbol, attempts=1, timeout=2,
                         background=True)
        return book(response) if response else None

    try:
        comparison.start(today, feed, buffered, entries, trade_keys,
                         make_feed=lambda: OptionFeed(groww, today, entries), rest_bid=rest_bid)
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


# ----- Command: sync -----
def sync():
    """Copy the trade log to the "Local Log" tab, matching columns by header
    name, so columns can be rearranged in the sheet without breaking."""
    import gspread
    from dotenv import load_dotenv
    from gspread.utils import rowcol_to_a1

    load_dotenv(sel.BASE / ".env")
    client = gspread.service_account(
        filename=str(sel.BASE / "service_account.json"))
    sheet = client.open_by_key(os.environ["SHEET_ID"])
    try:
        tab = sheet.worksheet(SHEET_TAB)
    except gspread.WorksheetNotFound:
        tab = sheet.add_worksheet(SHEET_TAB, rows=1000, cols=len(COLUMNS))

    values = tab.get_all_values()
    header = values[0] if values else []
    header += [c for c in COLUMNS if c not in header]
    if tab.col_count < len(header):
        tab.add_cols(len(header) - tab.col_count)
    tab.update(range_name="A1", values=[header])
    key = header.index("Trade key")
    exit_reason = header.index("ATM CE exit reason")
    existing = {row[key]: (n, row) for n, row in enumerate(values[1:], 2)
                if len(row) > key and row[key]}

    def show(column, value):
        if value in (None, ""):
            return ""
        if column in PERCENT_COLUMNS:
            return percent_fraction(value)
        return value

    recent = str(sel.now().date() - timedelta(days=7))
    updates, appends = [], []
    for row in read_log():
        if row["Trade key"] in existing:
            n, old = existing[row["Trade key"]]
            old = old + [""] * (len(header) - len(old))
            if (row["Entry date"] < recent and old[exit_reason]
                    and old[exit_reason] == row["ATM CE exit reason"]):
                continue
            # Columns the sheet has but the log does not are left untouched.
            line = [show(c, row[c]) if c in row else old[i]
                    for i, c in enumerate(header)]
            updates.append({"range": f"A{n}", "values": [line]})
        else:
            appends.append([show(c, row.get(c)) for c in header])
    if updates:
        tab.batch_update(updates, value_input_option="USER_ENTERED")
    if appends:
        tab.append_rows(appends, value_input_option="USER_ENTERED")
    percent_format = {"numberFormat": {"type": "PERCENT", "pattern": "0.00%"}}
    tab.batch_format([
        {"range": f"{rowcol_to_a1(2, i)[:-1]}2:{rowcol_to_a1(2, i)[:-1]}",
         "format": percent_format}
        for i, column in enumerate(header, 1) if column in PERCENT_COLUMNS
    ])
    sel.log(f"sheet: {len(appends)} rows added, {len(updates)} updated")


# ----- Automatic mode -----
PREPARE_FROM = "08:00:00"     # prepare from this time on trading days
PREPARE_BEFORE_EXIT = "08:55:00"  # later than this, prepare after the exit
EXIT_FROM = "09:05:00"        # exit run starts (it waits for 9:15 itself)
PREPARE_UNTIL = "15:24:00"    # too late to prepare after this
ENTRY_FROM = "15:15:00"       # entry run starts (selects at 3:20, quotes 3:25)


def status_file(today):
    return sel.OUT_DIR / f"status_{today}.json"


def status(today):
    path = status_file(today)
    return json.loads(path.read_text()) if path.exists() else {}


def set_status(today, **values):
    sel.OUT_DIR.mkdir(exist_ok=True)
    path = status_file(today)
    path.write_text(json.dumps({**status(today), **values}, indent=1))


def prepared(today):
    """True when today's preparation finished without failed stocks."""
    path = sel.OUT_DIR / "prepared.json"
    if not path.exists():
        return False
    data = json.loads(path.read_text())
    return data["date"] == str(today) and not data["failed"]


def warm_regimes(groww, today):
    deadline = datetime.fromisoformat(f"{today}T{sel.REGIME_WARM_DEADLINE}").replace(tzinfo=sel.IST)
    return sel.prepare_regimes(groww, today, check_stop, deadline=deadline)


def keep_awake():
    """Stop the computer sleeping while this runs (closing the lid can
    still put a laptop to sleep, depending on its power settings)."""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    elif sys.platform == "darwin":
        import subprocess
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


def single_instance():
    """Refuse to start twice: a second copy would duplicate API calls."""
    import socket
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", 47613))
    except OSError:
        raise SystemExit("Already running in another window")
    return lock


class Memo:
    """Things the automatic mode remembers while it runs."""

    def __init__(self):
        self.said = set()
        self.sync_due = True       # sync once at start-up
        self.last_sync = 0.0
        self.prepare_tries = {}
        self.last_prepare = 0.0
        self.regime_scan_day = None
        self.next_exit_check = 0.0
        self.trailing = trailing.TrailingWatch()
        self.trailing_resume_day = None
        self.finishing_morning_exit = False

    def say(self, message):
        if message not in self.said:  # log each waiting message once
            self.said.add(message)
            sel.log(message)


def step(groww, memo):
    """Do the next due task, if any. Called every 20 seconds."""
    today, now_ = sel.now().date(), clock()
    scheduled = trading_day(today)
    rows = read_log()
    if publish_trailing_results(today, rows):
        memo.sync_due = True
    pending = scheduled and bool(due_rows(rows, today))

    # 1) Exit open trades (and record any missed exits).
    if pending and now_ >= EXIT_FROM and time.monotonic() >= memo.next_exit_check:
        sel.log("starting exit")
        memo.finishing_morning_exit = True
        try:
            result = exit_trades(groww, memo.trailing)
        finally:
            memo.finishing_morning_exit = False
            if memo.trailing.manual_quit_at is not None:
                request_stop()
        check_stop()
        memo.sync_due = True
        if result is not False:
            return
        now_ = clock()
        delay = 30 if now_ < EXIT_TIME else 300
        memo.next_exit_check = time.monotonic() + delay

    if scheduled and not pending and trailing.START <= now_ < trailing.END and \
            memo.trailing_resume_day != today:
        memo.trailing_resume_day = today
        start_trailing(groww, today, memo.trailing, rows)

    # 2) Copy new results to the Google Sheet (retried every 15 minutes).
    if memo.sync_due and time.time() - memo.last_sync > 900:
        memo.last_sync = time.time()
        try:
            sync()
            memo.sync_due = False
        except Exception as error:
            sel.log(f"sheet sync failed, will retry: {error!r}")

    if not scheduled:
        memo.say(f"{today}: scheduled NSE closure")
        return
    if pending and PREPARE_BEFORE_EXIT <= now_ < EXIT_TIME:
        memo.say(f"{today}: open trades; exit monitor takes priority")
        return

    # 3) Prepare history and indicators (up to 3 tries, 10 minutes apart).
    tries = memo.prepare_tries.get(today, 0)
    if not prepared(today) and PREPARE_FROM <= now_ < PREPARE_UNTIL \
            and tries < 3 and time.time() - memo.last_prepare > 600:
        memo.prepare_tries[today] = tries + 1
        memo.last_prepare = time.time()
        sel.log(f"Caching completed daily history for afternoon selection (try {tries + 1} of 3)")
        sel.prepare(groww, stop_check=check_stop)
        return

    done = status(today).get("entry")
    if (not done and sel.REGIME_SCAN_FROM <= now_ < ENTRY_FROM
            and memo.regime_scan_day != today and prepared(today)):
        memo.regime_scan_day = today
        if ((not BLOCK_EXPIRY_WINDOW or expiry_window_clear(today)[0])
                and not sel.regime_snapshot_path(today).exists()):
            warm_regimes(groww, today)
            return

    # 4) Entry: selection at 3:20, quotes at 3:25.
    if not done and now_ >= ENTRY_FROM:
        if now_ > ENTRY_HARD_STOP:
            set_status(today, entry="missed: started after 3:29:45 PM")
            sel.log("entry missed today: started too late")
        elif not prepared(today):
            if now_ >= PREPARE_UNTIL or tries >= 3:
                set_status(today, entry="missed: preparation not complete")
                sel.log("entry skipped today: preparation not complete")
        else:
            sel.log("starting entry")
            try:
                entry(groww)
                result = "done"
            except SystemExit as stop:  # deliberate stop, e.g. no picks
                result = f"stopped: {stop}"
            set_status(today, entry=result)
            memo.sync_due = True
        return
    if not done:
        memo.say(f"{today}: waiting for {ENTRY_FROM} IST entry setup; "
                 f"selection at 15:20 uses today's {sel.SELECTION_CUTOFF} IST prices")
    else:
        memo.say(f"{today}: entry {done}; waiting for the next exit")


def listen_for_quit(memo):
    """Read a quit command without blocking shutdown on console input."""
    import msvcrt

    command = []
    try:
        while not STOP_REQUESTED:
            if not msvcrt.kbhit():
                time.sleep(0.1)
                continue
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()  # discard the rest of a special key
            elif key in ("\r", "\n"):
                print(flush=True)
                if "".join(command).strip().lower() == "quit":
                    close_comparisons = memo.trailing.request_manual_quit(sel.now())
                    if not close_comparisons or not memo.finishing_morning_exit:
                        request_stop()
                    return
                command.clear()
            elif key == "\b":
                if command:
                    command.pop()
                    print("\b \b", end="", flush=True)
            elif key.isprintable():
                command.append(key)
                print(key, end="", flush=True)
    except OSError:
        return  # Ctrl+C still works if the console stops accepting input.


def auto():
    global STOP_REQUESTED
    with single_instance():
        STOP_REQUESTED = False
        previous_handler = signal.signal(signal.SIGINT, request_stop)
        key_listener = None
        memo = Memo()
        try:
            keep_awake()
            if sys.platform == "win32" and sys.stdin is not None and sys.stdin.isatty():
                key_listener = Thread(target=listen_for_quit, args=(memo,), daemon=True)
                key_listener.start()
            quit_prompt = ("Type quit and press Enter, or press Ctrl+C to stop."
                           if key_listener else "Press Ctrl+C to stop.")
            sel.log(f"automatic mode started. {quit_prompt}")
            groww = sel.connect()
            while True:
                check_stop()
                try:
                    step(groww, memo)
                except KeyboardInterrupt:
                    raise
                except BaseException as error:  # never stop on one failed step
                    sel.log(f"step failed: {error!r}; trying again in a minute")
                    wait_or_stop(40)
                wait_or_stop(20)
        except KeyboardInterrupt:
            pass
        finally:
            request_stop()
            try:
                memo.trailing.close()
                quit_at = memo.trailing.manual_quit_at
                if quit_at is not None:
                    publish_trailing_results(quit_at.date(), read_log())
            finally:
                if key_listener is not None:
                    key_listener.join(timeout=0.5)
                signal.signal(signal.SIGINT, previous_handler)
    sel.log("Quit successful. Thank you!")


def manual_exit(groww):
    """Run the same morning exit and trailing comparison from the CLI."""
    with single_instance():
        comparison = trailing.TrailingWatch()
        try:
            exit_trades(groww, comparison)
            while comparison.active:
                wait_or_stop(0.25)
            publish_trailing_results(sel.now().date(), read_log())
        finally:
            comparison.close()


# ----- Entry point -----
if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "auto"
    if command == "auto":
        auto()
    elif command == "sync":
        sync()
    elif command in {"check", "entry", "exit"}:
        client = sel.connect()
        {"check": check, "entry": entry, "exit": manual_exit}[command](client)
    else:
        raise SystemExit(__doc__)
