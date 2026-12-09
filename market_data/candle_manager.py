"""Candle requests, parsing and completed-bar validation."""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from statistics import mean
from threading import Lock
from typing import NamedTuple

from config.cash_equity import BAR, SESSION_CLOSE, SESSION_OPEN
from config.settings import IST
from core.scheduler import check_stop, wait_or_stop
from market_data.clock import now
from market_data.groww_client import retry
from market_data.market_calendar import at, is_session, next_session, prior_sessions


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
            f"history {symbol}", attempts=1 if timeout is not None else 4, client=groww,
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
            check_stop()
            with self._lock:
                delay = self._last_request + 1 / self.cfg.requests_per_second - time.monotonic()
                if deadline is not None and now() + timedelta(seconds=max(delay, 0)) >= deadline:
                    break
                if delay > 0:
                    wait_or_stop(delay)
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
