"""Closing Strength market cap, stock ranking and screening metrics."""
import pandas as pd

from indicators.ema import series_ema as ema
from indicators.rsi import series_rsi as rsi
from market_data.closing_strength_data import at, completed, load_hist, location, partial_daily, pct, require


def market_cap(flags, short_day):
    count = sum(flags)
    cap = 5 if count == 3 else 2 if count else 0
    return min(cap, 2) if short_day else cap


def rank(rows):
    if not rows:
        return []
    for field in ('relative_return', 'close_location', 'rvol'):
        lo = min((r[field] for r in rows))
        hi = max((r[field] for r in rows))
        for r in rows:
            r[field + '_norm'] = (r[field] - lo) / (hi - lo) if hi > lo else 0.5
    for r in rows:
        r['score'] = 0.3 * r['relative_return_norm'] + 0.2 * r['close_location_norm'] + 0.2 * r['rvol_norm'] + 0.15 * r['sector_up'] + 0.15 * r['macd_rising']
    rows.sort(key=lambda r: (-r['score'], -r['relative_return'], r['symbol']))
    for i, r in enumerate(rows, 1):
        r['rank'] = i
    return rows


def equity_metrics(g, d, s, cal, nifty_return):
    f = g.candles('NSE-' + s, 'CASH', at(d, 9, 15), at(d, 15, 15), '5minute')
    x = completed(f, d, 15, 15)
    p = float(x.close.iloc[-1])
    ds = partial_daily(d, s, p, cal)
    e20 = float(ema(ds, 20).iloc[-1])
    e50 = float(ema(ds, 50).iloc[-1])
    rs = rsi(ds)
    change = pct(p, ds.iloc[-2])
    loc = location(p, float(x.low.min()), float(x.high.max()))
    hour = pct(p, x.loc[at(d, 14, 10), 'close'])
    require(x.volume.notna().all() and (x.volume >= 0).all() and (x.volume.sum() > 0), 'Missing current volume')
    vwap = float(((x.high + x.low + x.close) / 3 * x.volume).sum() / x.volume.sum())
    h = load_hist(d, s, '5m')
    vols = []
    hist = []
    for day in cal.previous(d, 20):
        a = completed(h, day, 15, 15)
        require(a.volume.notna().all() and (a.volume >= 0).all() and (a.volume.sum() > 0), 'Invalid historical RVOL volume')
        vols.append(a.volume.sum())
        hist.append(completed(h, day, 15, 30))
    rv = float(x.volume.sum() / (sum(vols) / 20))
    allbars = pd.concat(hist + [x])
    c15 = allbars.close.groupby(allbars.index.floor('15min')).last()
    macd = ema(c15, 12) - ema(c15, 26)
    histogram = (macd - ema(macd, 9)).dropna()
    require(len(histogram) >= 3, 'MACD warmup')
    last3 = [float(v) for v in histogram.iloc[-3:]]
    r = dict(symbol=s, ltp=p, ema20=e20, ema50=e50, day_change=change, close_location=loc, vwap_proxy=vwap, rvol=rv, rsi=rs, last_hour_return=hour, nifty_hour_return=nifty_return, relative_return=hour - nifty_return, macd_hist=last3, macd_rising=int(last3[0] < last3[1] < last3[2]), volume=float(x.volume.sum()), avg_volume_20=float(sum(vols) / 20))
    tests = {'R9': p > e20 > e50, 'R10': 0.5 <= change <= 3.5, 'R11': loc >= 0.75, 'R12': p > vwap, 'R13': rv >= 1.5, 'R14': 55 <= rs <= 70, 'R15': hour > 0 and hour > nifty_return}
    r['failed_rules'] = [k for k, v in tests.items() if not v]
    return r


def futures_metrics(g, d, cal, fut):
    prev = cal.previous(d, 1)[0]
    symbol = fut.groww_symbol
    prior = g.candles(symbol, 'FNO', at(prev, 0, 0), at(d, 0, 0), '1day')
    prior = prior[prior.index.date == prev]
    require(len(prior) == 1, 'Missing prior futures candle')
    x = g.candles(symbol, 'FNO', at(d, 15, 0), at(d, 15, 15), '5minute')
    require(at(d, 15, 10) in x.index, 'Missing 15:10–15:15 futures candle')
    last = x.loc[at(d, 15, 10)]
    return (pct(last.close, prior.close.iloc[-1]), pct(last.oi, prior.oi.iloc[-1]))
