"""Closing Strength's point-in-time Groww inputs and price snapshots."""
import json
import logging
import math
import time
from datetime import time as clock, timedelta

import pandas as pd

from config.closing_strength import CACHE, DATA, NIFTY50
from core.scheduler import check_stop, wait_or_stop
from market_data import market_calendar
from market_data.candle_manager import candle_timestamp
from market_data.clock import now
from market_data.instrument_manager import feed_instruments, instruments

LOG = logging.getLogger(__name__)


def at(day, hour, minute, second=0):
    return market_calendar.at(day, clock(hour, minute, second))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def positive(x):
    return math.isfinite(float(x)) and float(x) > 0


def pct(a, b):
    require(positive(a) and positive(b), 'Invalid return prices')
    return 100 * (float(a) / float(b) - 1)


def location(p, low, high):
    require(positive(low) and high > low and (low <= p <= high), 'Invalid day range')
    return (p - low) / (high - low)


def spread(bid, ask):
    require(positive(bid) and positive(ask) and (ask >= bid), 'Invalid bid/ask')
    return 100 * (ask - bid) / ((ask + bid) / 2)


def inputs():
    u = pd.read_csv(DATA / 'nifty200.csv')
    b = pd.read_csv(NIFTY50, encoding='utf-8-sig')
    for x, n in ((u, 200), (b, 50)):
        x['Symbol'] = x['Symbol'].str.strip().str.upper()
        require(len(x) == n and x.Symbol.nunique() == n, f'Expected {n} current constituents')
    mapping = pd.read_csv(DATA / 'sectors.csv').dropna(subset=['Symbol', 'SectorIndex'])
    require(mapping.Symbol.is_unique, 'Duplicate sector mapping')
    sectors = {str(k).strip().upper(): str(v).strip() for k, v in zip(mapping.Symbol, mapping.SectorIndex)}
    return (set(u.Symbol), sorted(b.Symbol), sectors)


def events(d, next_day):
    x = json.loads((DATA / 'events.json').read_text(encoding="utf-8"))
    require(x.get('verified') is True and x.get('checked_on') == str(d) and x.get('target_date') == str(next_day),
            'Event calendar not verified for this session and next session')
    require(isinstance(x.get('excluded_symbols'), list), 'Missing exclusions list')
    return {str(s).strip().upper() for s in x['excluded_symbols']}


class ClosingData:
    """Share the engine's credentials and live-data throttle."""

    def __init__(self, client):
        self.client = client
        self.last_request = 0.0
        self.master_day = None
        self.master_table = None

    def call(self, fn, **kwargs):
        check_stop()
        wait_or_stop(0.26 - (time.monotonic() - self.last_request))
        self.last_request = time.monotonic()
        result = fn(**kwargs)
        if not isinstance(result, dict):
            raise ValueError("Unexpected Groww API response")
        return result

    def candles(self, symbol, segment, start, end, interval):
        payload = self.call(self.client.get_historical_candles,
                            exchange="NSE", segment=segment, groww_symbol=symbol,
                            start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
                            end_time=end.strftime("%Y-%m-%d %H:%M:%S"),
                            candle_interval=interval)
        rows = payload.get("candles", [])
        require(bool(rows), f"No candles {symbol}")
        fields = ["ts", "open", "high", "low", "close", "volume", "oi"]
        frame = pd.DataFrame([list(row[:7]) + [None] * max(0, 7 - len(row)) for row in rows], columns=fields)
        frame["ts"] = frame["ts"].map(candle_timestamp)
        for column in fields[1:]:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.set_index("ts").sort_index()
        return frame.loc[~frame.index.duplicated(keep="last")]

    def watch(self, day, symbols, *, segment="CASH", prices=True, depth=False):
        resolved = feed_instruments(self.instrument_table(day), segment, symbols)
        return self.client.feed.watch(prices=resolved if prices else None, depth=resolved if depth else None)

    def ltp(self, watch, symbols):
        snapshot = watch.prices(symbols)
        prices = {symbol: tick.value for symbol, tick in snapshot.items() if tick.status == "fresh"}
        return prices, {symbol: tick.price_fields() for symbol, tick in snapshot.items()}

    def quote(self, symbol, segment="FNO", *, background=False):
        params = dict(exchange="NSE", segment=segment, trading_symbol=symbol)
        if background:
            quote = self.client.get_quote(background=True, timeout=2, **params)
        else:
            quote = self.call(self.client.get_quote, **params)
        return quote, now()

    def instrument_table(self, day):
        if self.master_day != day:
            self.master_table = instruments(self.client, day)
            self.master_day = day
        return self.master_table

    def master(self, day):
        table = self.instrument_table(day)
        frame = table.loc[(table.exchange == "NSE") & (table.segment == "FNO")].copy()
        frame["expiry"] = pd.to_datetime(frame.expiry_date, errors="coerce").dt.date
        for column in ("strike_price", "lot_size"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame


def contracts(f, symbol, d, next_day):
    x = f[f.underlying_symbol == symbol]
    ce = x[(x.instrument_type == 'CE') & (x.expiry >= d)]
    require(not ce.empty, 'No CE contracts')
    expiry = min(ce.expiry)
    require((expiry - d).days + 1 > 4 and expiry > next_day, 'Expiry exclusion')
    ce = ce[ce.expiry == expiry].dropna(subset=['strike_price', 'lot_size']).sort_values('strike_price')
    fut = x[(x.instrument_type == 'FUT') & (x.expiry >= d)].sort_values('expiry')
    require(not ce.empty and (not fut.empty), 'Missing option/futures master')
    return (ce, fut.iloc[0])


def atm(ce, p):
    return ce.assign(distance=(ce.strike_price - p).abs()).sort_values(['distance', 'strike_price']).iloc[0]


def history_path(d, s, kind):
    return CACHE / str(d) / f'{s.encode().hex()}_{kind}.pkl'


def load_hist(d, s, kind):
    return pd.read_pickle(history_path(d, s, kind))


def save_hist(d, s, kind, f):
    p = history_path(d, s, kind)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    f.to_pickle(tmp)
    tmp.replace(p)


def prepare(g, d, cal, *, deadline=None):
    require(cal.is_session(d), 'Not a trading session')
    u, b, sectors = inputs()
    prev = cal.previous(d, 20)
    m = g.master(d)
    eligible = u & set(m.underlying_symbol.dropna())
    daily = set(b) | eligible | {'NIFTY'} | {sectors[s] for s in eligible if s in sectors}
    failures = 0
    for s in sorted(daily):
        check_stop()
        if deadline is not None and now() >= deadline:
            LOG.info("Closing Strength history preparation reached its cutoff")
            return False
        try:
            p = history_path(d, s, 'daily')
            if not p.exists():
                f = g.candles('NSE-' + s, 'CASH', at(d - timedelta(days=175), 0, 0), at(d, 0, 0), '1day')
                save_hist(d, s, 'daily', f[f.index.date < d])
            if s in eligible:
                p = history_path(d, s, '5m')
                if not p.exists():
                    start = at(prev[0], 9, 15)
                    end = at(prev[-1], 15, 30)
                    parts = []
                    while start < end:
                        stop = min(start + timedelta(days=25), end)
                        parts.append(g.candles('NSE-' + s, 'CASH', start, stop, '5minute'))
                        start = stop
                    f = pd.concat(parts).sort_index()
                    save_hist(d, s, '5m', f[~f.index.duplicated(keep='last')])
        except Exception as e:
            failures += 1
            LOG.error('PREP %s: %s', s, e)
    LOG.info('Closing Strength history preparation finished with %d data errors', failures)
    return failures == 0


def completed(f, d, hh, mm):
    end = at(d, hh, mm)
    start = at(d, 9, 15)
    x = f[(f.index >= start) & (f.index + pd.Timedelta(minutes=5) <= end)]
    expected = pd.date_range(start, end - pd.Timedelta(minutes=5), freq='5min')
    require(x.index.equals(expected), f'Missing/misaligned 5m bars for {d} through {hh}:{mm:02}')
    require(x[['open', 'high', 'low', 'close']].notna().all().all() and (x[['open', 'high', 'low', 'close']] > 0).all().all(), 'Invalid OHLC')
    return x


def daily_series(d, s, cal):
    f = load_hist(d, s, 'daily')
    require(len(f) >= 60 and f.index[-1].date() == cal.previous(d, 1)[0], 'Missing prior daily close or warmup')
    require(list(f.index[-60:].date) == cal.previous(d, 60), 'Daily history missing or non-standard session')
    require(f.close.notna().all() and (f.close > 0).all(), 'Invalid daily close')
    return f.close


def partial_daily(day, symbol, price, calendar):
    return pd.concat([daily_series(day, symbol, calendar), pd.Series([price], index=[at(day, 15, 15)])])
