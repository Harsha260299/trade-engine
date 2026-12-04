"""Groww market data, session validation and point-in-time split adjustment."""
import csv
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import mean
from threading import Lock
from typing import NamedTuple

from btst_select import HOLIDAYS, IST, UNIVERSE_DIR, candle_timestamp, now

from .config import BAR, SESSION_CLOSE, SESSION_OPEN


class DataUnavailable(ValueError):
    """A data problem to record on the affected stock."""


class Candle(NamedTuple):
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def close_strength(self):
        return (self.close - self.low) / (self.high - self.low) if self.high > self.low else 0


class Quote(NamedTuple):
    timestamp: datetime
    price: float


def at(day, clock):
    return datetime.combine(day, clock, IST)


def is_session(day):
    return day.weekday() < 5 and day.isoformat() not in HOLIDAYS


def next_session(day):
    day += timedelta(days=1)
    while not is_session(day):
        day += timedelta(days=1)
    return day


def prior_sessions(day, count):
    sessions = []
    while len(sessions) < count:
        day -= timedelta(days=1)
        if is_session(day):
            sessions.append(day)
    return sessions[::-1]


def load_universe(cfg):
    members = {}
    for name, filename in cfg.universes:
        with (UNIVERSE_DIR / filename).open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if "Symbol" not in (reader.fieldnames or []):
                raise ValueError(f"{filename} needs a Symbol column")
            for row in reader:
                symbol = row["Symbol"].strip().upper()
                if not symbol:
                    continue
                company = (row.get("Company Name") or "").strip()
                stock = members.setdefault(symbol, {"stock_name": symbol, "universes": []})
                if company and stock["stock_name"] == symbol:
                    stock["stock_name"] = company
                if name not in stock["universes"]:
                    stock["universes"].append(name)
    if not members:
        raise ValueError("The cash-equity universe is empty")
    return members


def timestamp(raw):
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError:
            pass
    return candle_timestamp(raw)


def candles(raw, *, daily=False, index=False):
    """Keep only valid, unambiguous candles. Session checks catch missing slots."""
    result, conflicting = {}, set()
    for item in raw:
        try:
            stamp = timestamp(item[0])
            open_, high, low, close = map(float, item[1:5])
            volume = float(0 if index and (len(item) < 6 or item[5] is None) else item[5])
            if (not all(map(math.isfinite, (open_, high, low, close, volume)))
                    or not 0 < low <= min(open_, close) <= max(open_, close) <= high
                    or volume < 0 or (daily and not index and volume == 0)):
                continue
        except (IndexError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            continue
        key = stamp.date() if daily else stamp
        bar = Candle(stamp, open_, high, low, close, volume)
        if key in result and result[key] != bar:
            conflicting.add(key)
        result[key] = bar
    return {key: bar for key, bar in result.items() if key not in conflicting}


def slots(day, end, *, start=SESSION_OPEN):
    origin = at(day, start)
    count = (at(day, end) - origin) // BAR
    return [origin + i * BAR for i in range(count)]


def complete_daily(raw, expected, *, index=False):
    by_day = candles(raw, daily=True, index=index)
    if any(day not in by_day for day in expected):
        missing = next(day for day in expected if day not in by_day)
        raise DataUnavailable(f"missing or invalid daily candle for {missing}")
    return [by_day[day] for day in expected]


def complete_intraday(by_time, expected):
    for stamp in expected:
        if stamp not in by_time:
            raise DataUnavailable(f"missing or invalid 15-minute candle starting {stamp.isoformat()}")
    return [by_time[stamp] for stamp in expected]


@dataclass(frozen=True)
class SplitLedger:
    coverage_start: date
    coverage_end: date
    symbols: frozenset
    factors: dict

    @classmethod
    def read(cls, path):
        payload = json.loads(path.read_text(encoding="utf-8"))
        start = date.fromisoformat(payload["coverage_start"])
        end = date.fromisoformat(payload["coverage_end"])
        if start > end:
            raise ValueError("Invalid split ledger coverage dates")
        symbols = frozenset(name.strip().upper() for name in payload["symbols"])
        factors = {}
        for event in payload["splits"]:
            symbol = event["symbol"].strip().upper()
            day = date.fromisoformat(event["ex_date"])
            factor = float(event["price_factor"])
            if (not start <= day <= end or not math.isfinite(factor) or factor <= 0
                    or (symbol, day) in factors or (symbol not in symbols and "*" not in symbols)):
                raise ValueError(f"Invalid or duplicate split for {symbol} on {day}")
            factors[symbol, day] = factor
        return cls(start, end, symbols, factors)

    def check(self, symbol, start, end):
        if (start < self.coverage_start or end > self.coverage_end
                or (symbol not in self.symbols and "*" not in self.symbols)):
            raise DataUnavailable("split ledger does not cover this symbol and date range")

    def adjust(self, symbol, bars, through):
        self.check(symbol, bars[0].timestamp.date(), through)
        events = [(ex_date, factor) for (name, ex_date), factor in self.factors.items()
                  if name == symbol and ex_date <= through]
        if not events:
            return bars
        adjusted = []
        for bar in bars:
            factor = math.prod(factor for ex_date, factor in events if bar.timestamp.date() < ex_date)
            adjusted.append(Candle(bar.timestamp, bar.open * factor, bar.high * factor,
                                   bar.low * factor, bar.close * factor, bar.volume / factor))
        return adjusted


def slot_volume_ratios(previous, current):
    """Today's volumes divided by the mean for the same slot of prior sessions."""
    ratios = {}
    for bar, reference in zip(current, zip(*previous)):
        average = mean(prior.volume for prior in reference)
        ratios[bar.timestamp] = bar.volume / average if average > 0 else None
    if ratios[current[-1].timestamp] is None or current[-1].volume == 0:
        raise DataUnavailable("missing usable volume for the signal slot")
    return ratios


class GrowwData:
    def __init__(self, client, cfg):
        self.client = client
        self.cfg = cfg
        self._lock = Lock()
        self._last_request = 0.0

    def _request(self, call, deadline):
        last_error = None
        for _ in range(2):
            with self._lock:
                delay = self._last_request + 1 / self.cfg.requests_per_second - time.monotonic()
                if deadline is not None and now() + timedelta(seconds=max(delay, 0)) >= deadline:
                    break
                if delay > 0:
                    time.sleep(delay)
                self._last_request = time.monotonic()
            try:
                timeout = self.cfg.request_timeout_seconds
                if deadline is not None:
                    timeout = min(timeout, (deadline - now()).total_seconds())
                    if timeout <= 0:
                        break
                response = call(timeout)
                if deadline is not None and now() > deadline:
                    break
                return response
            except Exception as error:
                last_error = error
        if last_error is not None:
            raise DataUnavailable(f"Groww request failed ({type(last_error).__name__})")
        raise DataUnavailable("data request missed the collection deadline")

    def history(self, symbol, start, end, *, daily=False, deadline=None):
        interval = self.client.CANDLE_INTERVAL_DAY if daily else self.client.CANDLE_INTERVAL_MIN_15
        return self._history(symbol, start, end, interval, deadline)

    def minute_history(self, symbol, start, end):
        return self._history(symbol, start, end, self.client.CANDLE_INTERVAL_MIN_1, None)

    def _history(self, symbol, start, end, interval, deadline):
        client = self.client
        response = self._request(lambda timeout: client.get_historical_candles(
            exchange=client.EXCHANGE_NSE, segment=client.SEGMENT_CASH,
            groww_symbol=f"NSE-{symbol}", start_time=f"{start:%Y-%m-%d %H:%M:%S}",
            end_time=f"{end:%Y-%m-%d %H:%M:%S}", candle_interval=interval,
            timeout=timeout), deadline)
        if not isinstance(response, dict) or not isinstance(response.get("candles"), list):
            raise DataUnavailable("Groww returned an invalid candle response")
        return response["candles"]

    def quote(self, symbol, *, deadline):
        client = self.client
        response = self._request(lambda timeout: client.get_quote(
            exchange=client.EXCHANGE_NSE, segment=client.SEGMENT_CASH,
            trading_symbol=symbol, timeout=timeout), deadline)
        try:
            result = Quote(timestamp(response["last_trade_time"]), float(response["last_price"]))
            if math.isfinite(result.price) and result.price > 0:
                return result
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            pass
        raise DataUnavailable("missing valid exchange-timestamped quote")

    def map(self, symbols, task):
        """Collect symbol results independently while sharing the request throttle."""
        def attempt(symbol):
            try:
                return task(symbol), None
            except DataUnavailable as error:
                return None, str(error)

        with ThreadPoolExecutor(max_workers=self.cfg.workers) as pool:
            return dict(zip(symbols, pool.map(attempt, symbols)))
