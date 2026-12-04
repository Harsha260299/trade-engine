"""BTST momentum, MACD and regime paper selection at 3:20 PM IST.

Read-only market data. This script contains no order functions.

    python btst_select.py check            # login and one-stock test
    python btst_select.py prepare          # run on the trading day, before entry
    python btst_select.py select           # run between 15:20 and 15:29 IST
    python btst_select.py select --test    # any time; writes TEST files only
"""
import csv
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import btst_regimes as regimes

# ----- Settings -----
# All times are Indian time, whatever the laptop clock's time zone is.
IST = ZoneInfo("Asia/Kolkata")
BASE = Path(__file__).resolve().parent
UNIVERSE_DIR = BASE / "universe"
OUT_DIR = BASE / "output"
TOKEN_FILE = BASE / ".token.json"  # secret: never share or commit

# Priority order. Each CSV needs a "Symbol" column.
UNIVERSES = [
    ("NIFTY 50", "nifty50.csv"),
    ("NIFTY BANK", "niftybank.csv"),
    ("NIFTY MIDCAP 150", "niftymidcap150.csv"),
]
CORE = [name for name, _ in UNIVERSES]

# Base strategies from the rule book: id -> (name, selection method).
BASES = {
    "PF": ("Priority Fill", "priority"),
    "P5": ("Pooled Top 5", "pooled"),
    "P6": ("Pooled Priority Top 5 N-100", "nifty100_priority"),
}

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


def strategy_list():
    """All 27 strategies: (id, name, method, stop-loss, MACD filter or None).

    6 rule book strategies (each base with and without stop-loss) and
    21 MACD strategies (each base x 7 filters, all with stop-loss).
    Every strategy applies momentum > 9%, F&O and lot size <= 10,000.
    """
    out = []
    for base, (name, method) in BASES.items():
        out.append((base, name, method, "Yes", None))
        out.append((base + "_NSL", name + " (No SL)", method, "No", None))
    for base, (name, method) in BASES.items():
        for number, (label, condition) in MACD_FILTERS.items():
            out.append((f"{base}_MACD_{number}", f"{name} - {label}",
                        method, "Yes", condition))
    return out

# Strategy parameters. Changing these changes which stocks are picked.
# FAST/SLOW/SIGNAL: MACD periods. MOMENTUM_MIN: 0.09 means strictly above 9%.
FAST, SLOW, SIGNAL = 12, 26, 9
MOMENTUM_DAYS = 30
MOMENTUM_MIN = 0.09
MIN_CANDLES = 200
MAX_PICKS = 5
MAX_LOT = 10_000
N100 = "NIFTY 100"
SELECTION_CUTOFF = "15:10:00"  # IST, end of the 14:59 one-minute candle
SELECTION_PRICE_AS_OF = "selection_price_as_of_ist"
REGIME_SCAN_FROM = "15:12:00"  # allow the 14:45–15:00 candle to publish
REGIME_WARM_DEADLINE = "15:19:45"
REGIME_SCAN_DEADLINE = "15:24:30"  # leave time for 15:25 entry quote setup
REGIME_BAR = timedelta(minutes=15)
# NSE trading closures, including dates added by later exchange circulars.
HOLIDAYS = {date.fromisoformat(line).isoformat()
            for raw in (BASE / "market_holidays.txt").read_text(encoding="utf-8").splitlines()
            if (line := raw.split("#", 1)[0].strip())}


# ----- Logging -----
def now():
    return datetime.now(IST)


def log(message):
    line = f"{now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    OUT_DIR.mkdir(exist_ok=True)
    with open(OUT_DIR / "run.log", "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


# ----- Login and token handling -----
# Create a new token from the data key and TOTP secret in .env.
def request_token():
    import pyotp
    from dotenv import load_dotenv
    from growwapi import GrowwAPI

    load_dotenv(BASE / ".env")
    key = os.environ["GROWW_DATA_API_KEY"]
    secret = os.environ["GROWW_DATA_TOTP_SECRET"]
    return GrowwAPI.get_access_token(api_key=key, totp=pyotp.TOTP(secret).now())


# Most recent 06:00 IST; tokens created before it are treated as expired.
def last_six_am():
    six = now().replace(hour=6, minute=0, second=0, microsecond=0)
    return six if now() >= six else six - timedelta(days=1)


def get_token(force=False):
    """Return (token, created), reusing the cache until the next 06:00 IST."""
    if not force and TOKEN_FILE.exists():
        try:
            saved = json.loads(TOKEN_FILE.read_text())
            created = datetime.fromisoformat(saved["created"])
            if created >= last_six_am() and saved["token"]:
                return saved["token"], created
        except (ValueError, KeyError, TypeError):
            pass  # unreadable cache: generate a new token
    token, created = request_token(), now()
    TOKEN_FILE.write_text(json.dumps(
        {"token": token, "created": created.isoformat()}))
    os.chmod(TOKEN_FILE, 0o600)
    log("new access token generated")
    return token, created


def new_api(token):
    from growwapi import GrowwAPI
    return GrowwAPI(token)


# Wraps the Groww client so the token can be replaced during a run.
class Client:
    """Groww client that can replace an expired token while running."""

    def __init__(self):
        self.refresh(force=False)

    def refresh(self, force=True):
        token, self.token_time = get_token(force)
        self.api = new_api(token)

    def __getattr__(self, name):
        if name == "api":
            raise AttributeError(name)
        # Tokens expire daily at 06:00 IST; renew before the next request.
        if self.token_time < last_six_am():
            self.refresh()
        return getattr(self.api, name)


# Decide from the error text whether a new token could help.
def is_auth_error(error):
    text = f"{type(error).__name__} {error}".lower()
    return any(w in text for w in ("authenti", "authoris", "authoriz",
                                   "token", "401"))


def connect():
    client = Client()
    CLIENTS.append(client)
    return client


CLIENTS = []


# Retry a failed request, waiting 2, 4, then 8 seconds.
def retry(call, label, attempts=4):
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except Exception as error:  # SDK raises several exception types
            log(f"{label}: attempt {attempt} failed: {error}")
            if attempt == attempts:
                raise
            if is_auth_error(error):
                for client in CLIENTS:
                    try:
                        client.refresh()
                    except Exception as failure:
                        log(f"token refresh failed: {failure}")
            time.sleep(2 ** attempt)


# ----- Market data -----
def load_universe():
    """Return {symbol: [universe names in priority order]}."""
    members = {}
    for name, filename in UNIVERSES + [(N100, "nifty100.csv")]:
        path = UNIVERSE_DIR / filename
        with open(path, newline="", encoding="utf-8-sig") as handle:
            symbols = [row["Symbol"].strip() for row in csv.DictReader(handle)]
        if not symbols:
            raise SystemExit(f"{filename} is empty")
        log(f"{name}: {len(symbols)} symbols")
        for symbol in symbols:
            members.setdefault(symbol, []).append(name)
    return members


# Groww may return a timestamp number or a date string; accept both.
def candle_date(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, IST).date()
    return date.fromisoformat(str(value)[:10])


def candle_timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, IST)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)


def daily_candles(groww, symbol, today, *, ranges=3, timeout=None):
    """Completed daily high, low and close before today, by date."""
    candles = {}
    end = today - timedelta(days=1)
    for _ in range(ranges):  # the full 3 x 180 days warm up the existing MACD screen
        start = end - timedelta(days=179)
        response = retry(
            lambda: groww.get_historical_candles(
                exchange=groww.EXCHANGE_NSE,
                segment=groww.SEGMENT_CASH,
                groww_symbol=f"NSE-{symbol}",
                start_time=f"{start} 09:15:00",
                end_time=f"{end} 15:30:00",
                candle_interval=groww.CANDLE_INTERVAL_DAY,
                timeout=timeout,
            ),
            f"history {symbol}", attempts=1 if timeout is not None else 4,
        )
        for candle in response.get("candles") or []:
            day = candle_date(candle[0])
            if day < today and candle[4] is not None:
                candles[day] = candle[2:5]
        end = start - timedelta(days=1)
        time.sleep(0.3)
    return dict(sorted(candles.items()))


def daily_closes(groww, symbol, today):
    """Completed daily closes before today, as {date: close}."""
    return {day: float(bar[2]) for day, bar in daily_candles(groww, symbol, today).items()}


# ----- MACD calculation -----
# EMA smoothing factor, for example 2/13 for a 12-day EMA.
def alpha(period):
    return 2 / (period + 1)


# Advance an EMA by one day using the new value.
def step(previous, value, period):
    return previous + alpha(period) * (value - previous)


def instruments(groww, today):
    """Groww instrument table, downloaded once per day and cached."""
    import pandas as pd
    cache = OUT_DIR / f"instruments_{today}.pkl"
    if cache.exists():
        return pd.read_pickle(cache)
    table = retry(lambda: groww.get_all_instruments(), "instruments")
    OUT_DIR.mkdir(exist_ok=True)
    table.to_pickle(cache)
    return table


def company_names(table):
    cash = table[(table["exchange"] == "NSE") & (table["segment"] == "CASH")]
    return dict(zip(cash["trading_symbol"], cash["name"]))


def lot_sizes(table, today):
    """{symbol: lot size} from the nearest unexpired stock call expiry."""
    calls = table[(table["exchange"] == "NSE") & (table["segment"] == "FNO")
                  & (table["instrument_type"] == "CE")]
    nearest = {}
    for symbol, expiry, lot in zip(calls["underlying_symbol"],
                                   calls["expiry_date"], calls["lot_size"]):
        expiry = str(expiry)[:10]
        if expiry < str(today):
            continue
        if symbol not in nearest or expiry < nearest[symbol][0]:
            nearest[symbol] = (expiry, int(lot))
    if not nearest:
        raise SystemExit("No stock call contracts found; check instruments")
    return {symbol: lot for symbol, (_, lot) in nearest.items()}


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


# ----- Command: check -----
def check(groww):
    today = now().date()
    closes = daily_closes(groww, "RELIANCE", today)
    state = indicator_state(list(closes.values()))
    ltp = groww.get_ltp(segment=groww.SEGMENT_CASH,
                        exchange_trading_symbols="NSE_RELIANCE")
    price = ltp["NSE_RELIANCE"]
    result = evaluate(state, price)
    log(f"RELIANCE candles={len(closes)} last={max(closes)} ltp={price}")
    log(f"MACD={result['macd']:.4f} signal={result['signal']:.4f} "
        f"histogram={result['histogram']:.4f} (compare with Groww's chart)")


# ----- Command: prepare -----
# Slow work done before entry: history, 30-day-old close, EMAs and lot sizes.
def prepare(groww, stop_check=None):
    today = now().date()
    members = load_universe()
    # stocks: ready to screen. rejected: not enough data.
    # failed: request errors, which block today's selection.
    stocks, rejected, failed = {}, {}, []
    table = instruments(groww, today)
    lots = lot_sizes(table, today)
    names = company_names(table)
    for number, (symbol, universes) in enumerate(members.items(), 1):
        if stop_check is not None:
            stop_check()
        try:
            daily = daily_candles(groww, symbol, today)
            closes = {day: float(bar[2]) for day, bar in daily.items()}
        except Exception:
            failed.append(symbol)
            continue
        # Close from 30 calendar days ago, or the last trading day before that.
        cutoff = today - timedelta(days=MOMENTUM_DAYS)
        old_days = [day for day in closes if day <= cutoff]
        if not old_days:
            rejected[symbol] = "no historical close 30 days ago"
            continue
        old_day = max(old_days)
        stocks[symbol] = {
            "universes": universes,
            "company": names.get(symbol, symbol),
            "lot_size": lots.get(symbol),  # None = no F&O call contract
            "candles": len(closes),
            "old_date": str(old_day),
            "old_close": closes[old_day],
            "last_date": str(max(closes)),
            "last_close": list(closes.values())[-1],
            **indicator_state(list(closes.values())),
        }
        if 0 < lots.get(symbol, 0) <= MAX_LOT and regimes.parent_index(universes):
            stocks[symbol]["regime_daily"] = {
                str(day): bar for day, bar in list(daily.items())[-regimes.DAILY_HISTORY:]
            }
        if number % 25 == 0:
            log(f"prepared {number}/{len(members)}")

    # If no stock matched an F&O contract, the symbol formats probably differ;
    # the rule book strategies would silently pick nothing.
    fno = sum(1 for s in stocks.values() if s["lot_size"])
    log(f"stocks with F&O call contracts: {fno}/{len(stocks)}")
    if fno == 0:
        raise SystemExit("No stock matched an F&O contract; check symbols")

    # Every stock must end on the same completed candle.
    latest = max((s["last_date"] for s in stocks.values()), default="")
    failed += [k for k, s in stocks.items() if s["last_date"] != latest]

    OUT_DIR.mkdir(exist_ok=True)
    # Save the historical inputs so the afternoon screen needs only cutoff prices.
    payload = {"date": str(today), "last_candle": latest, "stocks": stocks,
               "rejected": rejected, "failed": failed}
    temp = OUT_DIR / "prepared.tmp"
    temp.write_text(json.dumps(payload, indent=1))
    os.replace(temp, OUT_DIR / "prepared.json")
    log(f"history cached={len(stocks)} rejected={rejected} failed={failed}")
    log(f"Historical daily candles through {latest}. "
        f"Stock selection will include today's {SELECTION_CUTOFF} IST cutoff prices.")


# ----- Command: select -----
# Live prices in batches of 50, the maximum per request.
def fetch_prices(groww, symbols):
    prices = {}
    for start in range(0, len(symbols), 50):
        batch = tuple(f"NSE_{s}" for s in symbols[start:start + 50])
        response = retry(
            lambda: groww.get_ltp(segment=groww.SEGMENT_CASH,
                                  exchange_trading_symbols=batch),
            "ltp batch",
        )
        prices.update({k.split("_", 1)[1]: v for k, v in response.items() if v})
        time.sleep(0.2)
    return prices


def cutoff_prices(groww, symbols, cutoff, stop_check, *, deadline=None):
    """Find the latest same-session close from a full minute by the cutoff."""
    session_start = cutoff.replace(hour=9, minute=15)
    recent_start = cutoff - timedelta(minutes=2)
    end = cutoff.strftime("%Y-%m-%d %H:%M:%S")

    def find_close(symbol, window_start):
        response = retry(
            lambda: groww.get_historical_candles(
                exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH,
                groww_symbol=f"NSE-{symbol}",
                start_time=window_start.strftime("%Y-%m-%d %H:%M:%S"), end_time=end,
                candle_interval=groww.CANDLE_INTERVAL_MIN_1, timeout=4,
            ),
            f"3:00 PM cutoff {symbol}", attempts=2,
        )
        latest = None
        for candle in response.get("candles") or []:
            try:
                stamp = candle_timestamp(candle[0])
                close = float(candle[4])
            except (AttributeError, IndexError, TypeError, ValueError, OverflowError, OSError):
                continue
            if (session_start <= stamp <= cutoff - timedelta(minutes=1)
                    and (latest is None or stamp > latest[1]) and math.isfinite(close) and close > 0):
                latest = (close, stamp)
        return latest

    prices = {}
    for index, symbol in enumerate(symbols, 1):
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            raise SystemExit("3:00 PM prices incomplete at 15:29 IST; entry skipped")
        try:
            latest = find_close(symbol, recent_start)
            if latest is None:
                time.sleep(0.3)
                latest = find_close(symbol, session_start)
        except Exception:
            latest = None  # retry() logged the failure
        if latest is not None:
            prices[symbol] = latest
        if index % 25 == 0 or index == len(symbols):
            log(f"3:00 PM candle checks {index}/{len(symbols)}; prices found {len(prices)}")
        time.sleep(0.3)
    return prices


def regime_snapshot_path(today):
    return OUT_DIR / f"regimes_{today}.json"


def regime_intraday(groww, symbol, cutoff, *, index=False):
    """Read only completed, regular-session 15-minute candles through the cutoff."""
    today = cutoff.date()
    start = today if index else today - timedelta(days=45)
    response = retry(
        lambda: groww.get_historical_candles(
            exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH,
            groww_symbol=f"NSE-{symbol}", start_time=f"{start} 09:15:00",
            end_time=f"{cutoff:%Y-%m-%d %H:%M:%S}",
            candle_interval=groww.CANDLE_INTERVAL_MIN_15, timeout=4,
        ),
        f"15-minute history {symbol}", attempts=1,
    )
    session_start = cutoff.replace(hour=9, minute=15)
    slots = [(session_start + i * REGIME_BAR).time()
             for i in range((cutoff - session_start) // REGIME_BAR)]
    days = {}
    for candle in response.get("candles") or []:
        try:
            stamp = candle_timestamp(candle[0])
            bar = regimes.price_range(candle[2:5])
            if bar is None or stamp.date() > today or stamp.time() not in slots:
                continue
            if index:
                if stamp.date() == today and stamp.time() == slots[-1]:
                    return bar[2]
                continue
            open_price, volume = float(candle[1]), float(candle[5])
        except (AttributeError, IndexError, TypeError, ValueError, OverflowError, OSError):
            continue
        if bar[1] <= open_price <= bar[0] and math.isfinite(volume) and volume >= 0:
            days.setdefault(stamp.date(), {})[stamp.time()] = (open_price, *bar, volume)
    if index:
        return None
    return {day: [bars[slot] for slot in slots] for day, bars in days.items()
            if all(slot in bars for slot in slots)}


def prepare_regimes(groww, today, stop_check=None, *, deadline=None, save_snapshot=True):
    """Cache the cutoff screen so entry can rank the new strategies quickly."""
    path = regime_snapshot_path(today)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log("Regime snapshot unreadable; rebuilding if time allows")
    cutoff = datetime.fromisoformat(f"{today}T{SELECTION_CUTOFF}").replace(tzinfo=IST)
    if now() < cutoff or (deadline is not None and now() >= deadline):
        return None
    data = json.loads((OUT_DIR / "prepared.json").read_text())
    if data["date"] != str(today) or data["failed"]:
        return None

    candidates = {symbol: stock for symbol, stock in data["stocks"].items()
                  if 0 < (stock["lot_size"] or 0) <= MAX_LOT
                  and regimes.parent_index(stock["universes"])}
    log(f"Regime scan: checking {len(candidates)} eligible stocks with data through 15:00 IST")
    benchmarks, rows, excluded = {}, {}, {}
    cutoff_markets = {regimes.parent_index(stock["universes"]) for stock in candidates.values()}
    for parent, code in regimes.BENCHMARKS.items():
        if parent not in cutoff_markets:
            continue
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            break
        try:
            closes = {day: float(bar[2]) for day, bar in
                      daily_candles(groww, code, today, ranges=1, timeout=4).items()}
            reference_days = list(closes)[-regimes.LOOKBACK:]
            price = regime_intraday(groww, code, cutoff, index=True)
            if (price is not None and len(reference_days) == regimes.LOOKBACK
                    and reference_days[-1].isoformat() == data["last_candle"]
                    and all(math.isfinite(closes[day]) and closes[day] > 0 for day in reference_days)):
                benchmarks[parent] = (reference_days, {**closes, today: price})
            else:
                log(f"Regime scan: missing cutoff or daily history for {parent}")
        except Exception as error:
            log(f"Regime scan: {parent} data unavailable ({type(error).__name__})")
        time.sleep(0.3)

    if candidates and not benchmarks:
        log("Regime scan could not confirm any parent benchmark")
        return None

    for count, (symbol, stock) in enumerate(candidates.items(), 1):
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            log(f"Regime scan paused at {count - 1}/{len(candidates)}; complete cutoff screen unavailable")
            return None
        parent = regimes.parent_index(stock["universes"])
        metrics = None
        if parent in benchmarks:
            reference_days, index_closes = benchmarks[parent]
            try:
                cached_daily = stock.get("regime_daily")
                if cached_daily is None:  # support a preparation cache made before regimes were added
                    history = daily_candles(groww, symbol, today, ranges=1, timeout=4)
                else:
                    history = {date.fromisoformat(day): bar for day, bar in cached_daily.items()}
                history = {day: bar for day, raw in history.items()
                           if (bar := regimes.price_range(raw)) is not None}
                if history and max(history).isoformat() == stock["last_date"]:
                    sessions = regime_intraday(groww, symbol, cutoff)
                    metrics = regimes.evaluate(history, sessions, today, reference_days, index_closes)
            except Exception as error:
                log(f"Regime scan: {symbol} data unavailable ({type(error).__name__})")
            time.sleep(0.3)

        if metrics is not None:
            rows[symbol] = {"regime_parent_index": parent, **metrics}
        else:
            excluded[symbol] = ("incomplete daily or intraday history" if parent in benchmarks
                                else f"{parent} benchmark unavailable")
        if count % 25 == 0 or count == len(candidates):
            log(f"Regime scan: checked {count}/{len(candidates)}; complete data for {len(rows)}")

    payload = {"cutoff": f"{cutoff:%Y-%m-%d %H:%M:%S}", "stocks": rows, "excluded": excluded}
    if save_snapshot and (rows or not candidates):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        os.replace(temp, path)
    log(f"Regime scan ready: {len(rows)} complete, {len(excluded)} excluded for missing data")
    return payload


def selection_ready(path):
    if not path.exists():
        return False
    with path.open(newline="", encoding="utf-8") as handle:
        rows = csv.DictReader(handle)
        if not {SELECTION_PRICE_AS_OF, "regime_close_strength"}.issubset(rows.fieldnames or []):
            return False
        strategy_names = {sid: name for sid, name, *_ in strategy_list()}
        strategy_names.update({sid: name for sid, name, _ in regimes.STRATEGIES})
        return all(row.get("strategy_id") in strategy_names and
                   row.get("strategy") == strategy_names[row["strategy_id"]] for row in rows)


# Fill up to 5 places in the configured index priority order.
# Stocks are ranked by momentum within each index; ties go alphabetically.
def priority_fill(rows, condition):
    picks, chosen = [], set()
    for priority, (universe, _) in enumerate(UNIVERSES, 1):
        # A stock in several indices counts only under its highest-priority one.
        eligible = sorted(
            (r for r in rows
             if next((u for u in CORE if u in r["universes"]), None) == universe
             and r["momentum"] > MOMENTUM_MIN and condition(r)),
            key=lambda r: (-r["momentum"], r["symbol"]),
        )
        for rank, row in enumerate(eligible, 1):
            if len(picks) == MAX_PICKS:
                return picks
            if row["symbol"] not in chosen:
                chosen.add(row["symbol"])
                picks.append({**row, "universe": universe,
                              "universe_priority": priority,
                              "momentum_rank": rank})
    return picks


def rulebook_pick(rows, method):
    """Selections for the six rule book strategies."""
    def order(row):
        return (-row["momentum"], row["symbol"])

    eligible = sorted(
        (r for r in rows
         if r["momentum"] > MOMENTUM_MIN
         and r["lot_size"] is not None and r["lot_size"] <= MAX_LOT),
        key=order,
    )
    core = [r for r in eligible if set(r["universes"]) & set(CORE)]

    if method == "priority":
        return priority_fill(core, lambda r: True)
    if method == "pooled":
        picks = [{**r, "universe": next(u for u in CORE if u in r["universes"])}
                 for r in core[:5]]
    else:
        first = [{**r, "universe": N100} for r in eligible
                 if N100 in r["universes"]]
        second = [{**r, "universe": next(u for u in CORE if u in r["universes"])}
                  for r in core if N100 not in r["universes"]]
        picks = (first + second)[:MAX_PICKS]
    # Rank in the pooled list the stock was picked from.
    return [{**p, "universe_priority": "", "momentum_rank": rank}
            for rank, p in enumerate(picks, 1)]


def select(groww, test, stop_check=None):
    started = now()
    today = str(started.date())
    if not test:
        if started.weekday() >= 5 or today in HOLIDAYS:
            raise SystemExit("Not a trading day")
        if not "15:20" <= f"{started:%H:%M}" < "15:29":
            raise SystemExit("Outside 15:20-15:29 IST. Use --test.")

    # Test runs write separate files and never replace a real selection.
    prefix = "TEST_" if test else ""
    path = OUT_DIR / f"{prefix}picks_{today}.csv"
    if not test and selection_ready(path):
        raise SystemExit(f"{path.name} already exists; not overwriting")

    # Refuse to run on old or incomplete preparation.
    data = json.loads((OUT_DIR / "prepared.json").read_text())
    if data["date"] != today:
        raise SystemExit("prepared.json is not from today. Run prepare.")
    if data["failed"]:
        raise SystemExit(f"Preparation incomplete: {data['failed']}")

    symbols = list(data["stocks"])
    cutoff = datetime.fromisoformat(f"{today}T{SELECTION_CUTOFF}").replace(tzinfo=IST)
    if test and started < cutoff:
        prices = {symbol: (price, None) for symbol, price in fetch_prices(groww, symbols).items()}
        price_as_of = f"{now():%Y-%m-%d %H:%M:%S} (test live prices)"
    else:
        log("Fetching today's 3:00 PM IST cutoff prices for momentum and MACD")
        deadline = None if test else cutoff.replace(hour=15, minute=29)
        prices = cutoff_prices(groww, symbols, cutoff, stop_check, deadline=deadline)
        price_as_of = f"{cutoff:%Y-%m-%d %H:%M:%S}"

    regime_data = None
    if started >= cutoff:
        deadline = None if test else datetime.fromisoformat(
            f"{today}T{REGIME_SCAN_DEADLINE}").replace(tzinfo=IST)
        regime_data = prepare_regimes(groww, started.date(), stop_check, deadline=deadline,
                                      save_snapshot=not test)
        if regime_data is None:
            log("Regime screen unavailable for this entry window")
    regime_rows = regime_data["stocks"] if regime_data else {}
    regime_excluded = regime_data["excluded"] if regime_data else {}
    missing = [s for s in symbols if s not in prices and
               (data["stocks"][s]["lot_size"] or math.inf) <= MAX_LOT]
    if missing:
        if not regime_rows:
            raise SystemExit(f"No selection: required prices missing for {', '.join(missing)}")
        log(f"Momentum and MACD screens skipped: required prices missing for {', '.join(missing)}")
    snapshot = f"{now():%Y-%m-%d %H:%M:%S}"
    if not test and snapshot[11:16] >= "15:29":
        raise SystemExit("3:00 PM prices arrived after the selection window")

    def build_row(symbol, price, candle_start, as_of):
        stock = data["stocks"][symbol]
        return {
            "symbol": symbol, "company": stock["company"],
            "universes": stock["universes"], "price": price,
            SELECTION_PRICE_AS_OF: as_of,
            "selection_candle_start_ist": candle_start.strftime("%Y-%m-%d %H:%M:%S") if candle_start else "",
            "prev_close": stock["last_close"],
            "day_change": price / stock["last_close"] - 1,
            "lot_size": stock["lot_size"], "candles": stock["candles"],
            "old_date": stock["old_date"], "old_close": stock["old_close"],
            "momentum": price / stock["old_close"] - 1,
            **evaluate(stock, price),
        }

    rows = [build_row(symbol, *prices[symbol], price_as_of) for symbol in symbols if symbol in prices]
    for row in rows:
        if abs(row["day_change"]) > 0.20:
            log(f"CHECK {row['symbol']}: moved over 20% from last close (split/bonus?)")

    def add_picks(sid, name, stop_loss, picks):
        log(f"{sid}: {[p['symbol'] for p in picks] or 'no eligible stocks'}")
        for pick in picks:
            pick = {k: v for k, v in pick.items() if k != "universes"}
            output.append({"strategy_id": sid, "strategy": name,
                           "stop_loss": stop_loss, "trade_date": today,
                           "entry_timestamp": snapshot, **pick})

    # MACD strategies need enough history; rule book strategies do not.
    # A MACD strategy filters the stocks first, then applies the unchanged
    # rule book selection of its base strategy.
    macd_rows = [r for r in rows if r["candles"] >= MIN_CANDLES]
    output = []
    if not missing:
        for sid, name, method, stop_loss, condition in strategy_list():
            pool = rows if condition is None else [r for r in macd_rows if condition(r)]
            add_picks(sid, name, stop_loss, rulebook_pick(pool, method))

    regime_screen = [build_row(symbol, metrics["regime_price"], cutoff - REGIME_BAR,
                               regime_data["cutoff"]) | metrics
                     for symbol, metrics in regime_rows.items()]
    ranked = regimes.rank(regime_screen)
    for sid, name, signal in regimes.STRATEGIES:
        picks = [r for r in ranked if r[signal]][:MAX_PICKS]
        add_picks(sid, name, "Yes", [{**r, "universe": r["regime_parent_index"],
                                     "universe_priority": "", "momentum_rank": "", "regime_rank": rank}
                                    for rank, r in enumerate(picks, 1)])

    # Full screen, kept so any selection can be audited later.
    screen = OUT_DIR / f"{prefix}screen_{today}.csv"
    regime_by_symbol = {r["symbol"]: r for r in regime_screen}
    screen_rows = {r["symbol"]: r for r in rows}
    for symbol, r in regime_by_symbol.items():
        screen_rows.setdefault(symbol, r.copy()).update(
            {k: v for k, v in r.items() if k.startswith("regime_")})
        screen_rows[symbol]["regime_data_status"] = "ready"
    for symbol, reason in regime_excluded.items():
        if symbol in screen_rows:
            screen_rows[symbol]["regime_data_status"] = reason
    screen_fields = list(dict.fromkeys(k for r in screen_rows.values() for k in r))
    with open(screen, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=screen_fields or ["symbol", SELECTION_PRICE_AS_OF])
        writer.writeheader()
        writer.writerows(screen_rows.values())

    fields = list(dict.fromkeys(k for r in output for k in r))
    for field in ("strategy", "trade_date", SELECTION_PRICE_AS_OF, "regime_close_strength"):
        if field not in fields:
            fields.append(field)
    temp = path.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(output)
    os.replace(temp, path)
    log(f"saved {path.name} in {(now() - started).total_seconds():.1f}s, "
        f"using prices as of {price_as_of} IST")


# ----- Entry point: read the command and run it -----
if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in {"check", "prepare", "select"}:
        raise SystemExit(__doc__)
    client = connect()
    if command == "check":
        check(client)
    elif command == "prepare":
        prepare(client)
    else:
        select(client, "--test" in sys.argv)
