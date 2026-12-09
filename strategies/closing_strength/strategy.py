"""Closing Strength's frozen market snapshot and paper entry workflow."""
import logging
from contextlib import ExitStack

from config.closing_strength import LOT_CAP, VERSION
from core.scheduler import check_stop, wait_until_time as wait_until
from indicators.ema import series_ema as ema
from market_data.closing_strength_data import (
    at, atm, completed, contracts, daily_series, events, inputs, location, partial_daily, pct, positive, require, spread,
)
from market_data.clock import now
from market_data.quote_manager import stream_book as feed_book
from reporting.strategy_events import show_stage
from risk.profiles import VARIANTS
from strategies.closing_strength.signals import equity_metrics, futures_metrics, market_cap, rank

LOG = logging.getLogger(__name__)


def valid_lot(lot):
    return positive(lot) and float(lot).is_integer() and (lot <= LOT_CAP)


def afternoon(g, d, cal, repository):
    """Take scheduled snapshots, rank eligible stocks and simulate the entry fills."""
    require(cal.is_session(d), 'Not a trading session')
    require(now() < at(d, 15, 8), 'Start afternoon before 15:08; no late reconstruction')
    nxt = cal.next(d)
    u, b, sectors = inputs()
    excluded = events(d, nxt)
    m = g.master(d)
    eligible = sorted(u & set(m.underlying_symbol.dropna()))
    require(len(eligible) > 0, 'Empty F&O intersection')
    require(not repository.has_unclosed(), 'Unresolved previous trade; review before new entries')
    repository.start(d)
    subscriptions = ExitStack()
    try:
        symbols = set(eligible) | set(b) | {"NIFTY"} | {sectors[s] for s in eligible if s in sectors}
        cash = subscriptions.enter_context(g.watch(d, symbols))

        def ltp(symbols, stage):
            prices, metadata = g.ltp(cash, symbols)
            repository.audit(d, 'MARKET', 'LTP_SNAPSHOT', {'stage': stage, 'prices': metadata})
            unavailable = {symbol: tick['status'] for symbol, tick in metadata.items()
                           if tick['status'] != 'fresh'}
            if unavailable:
                LOG.warning("Closing Strength %s LTP unavailable: %s", stage, unavailable)
            return prices

        wait_until(at(d, 15, 6))
        specs = {}
        subscribed = set()
        prices = ltp(eligible, 'warmup')
        for s in eligible:
            try:
                require(s not in excluded, 'R7 event')
                require(s in sectors and bool(sectors[s]), 'Missing sector index mapping')
                ce, fut = contracts(m, s, d, nxt)
                require(s in prices, 'Missing warm-up LTP')
                specs[s] = (ce, fut)
                near = ce.assign(distance=(ce.strike_price - prices[s]).abs()).sort_values(['distance', 'strike_price']).head(5)
                subscribed.update(near.trading_symbol)
            except Exception as e:
                repository.audit(d, s, 'UNIVERSE_REJECT', {'reason': str(e)})
        feed = subscriptions.enter_context(g.watch(d, subscribed, segment="FNO", prices=False, depth=True))
        require(now() < at(d, 15, 10), 'Preparation missed market snapshot')
        wait_until(at(d, 15, 10))
        breadth = ltp([*b, 'NIFTY'], 'breadth')
        q, qt = g.quote('NIFTY', 'CASH')
        require(now() <= at(d, 15, 10, 20), 'Market snapshot too late')
        require(all((s in breadth for s in b)), 'Incomplete Nifty 50 breadth')
        changes = [pct(breadth[s], daily_series(d, s, cal).iloc[-1]) for s in b]
        adv = sum((x > 0 for x in changes))
        dec = sum((x < 0 for x in changes))
        require('NIFTY' in breadth, 'Missing Nifty index value')
        p = breadth['NIFTY']
        e = float(ema(partial_daily(d, 'NIFTY', p, cal), 20).iloc[-1])
        loc = location(p, float(q['ohlc']['low']), float(q['ohlc']['high']))
        flags = [p > e, loc >= 0.5, adv > dec]
        cap = market_cap(flags, cal.reduced(d))
        repository.audit(d, 'NIFTY', 'MARKET', dict(ltp=p, ema20=e, close_location=loc, advances=adv, declines=dec, ad_ratio=adv / dec if dec else None, flags=flags, cap=cap, quote_time=qt.isoformat(), breadth_rule='advances > declines'))
        if cap == 0 or not specs:
            repository.finish(d, 'NO_TRADE', 'Market cap zero or no eligible universe')
            show_stage("Selection", d, dict.fromkeys(VARIANTS, ()))
            return
        wait_until(at(d, 15, 15))
        depth = feed.get_market_depth()
        depth_time = now()
        feed.close()
        require(depth_time <= at(d, 15, 15, 5), 'Missed depth snapshot')
        sector_values = ltp(sorted({sectors[s] for s in specs}), 'sectors')
        require(now() <= at(d, 15, 15, 20), 'Sector snapshot too late')
        nf = completed(g.candles('NSE-NIFTY', 'CASH', at(d, 9, 15), at(d, 15, 15), '5minute'), d, 15, 15)
        nr = pct(nf.close.iloc[-1], nf.loc[at(d, 14, 10), 'close'])
        passed = []
        for s, (ce, fut) in specs.items():
            check_stop()
            require(now() < at(d, 15, 24, 30), 'Scan deadline missed; refuse partial-universe ranking')
            try:
                r = equity_metrics(g, d, s, cal, nr)
                if r['failed_rules']:
                    repository.audit(d, s, 'FILTER_REJECT', r)
                    continue
                option = atm(ce, r['ltp'])
                require(positive(option.lot_size) and float(option.lot_size).is_integer(), 'Invalid lot')
                lot = int(option.lot_size)
                bid, ask, _, _, ts = feed_book(depth, option.exchange_token, depth_time)
                r.update(contract=str(option.trading_symbol), expiry=str(option.expiry), strike=float(option.strike_price), lot=lot, screen_bid=bid, screen_ask=ask, screen_spread=spread(bid, ask), screen_book_ts=ts, screen_investment=ask * lot)
                if r['screen_spread'] > 2 or not valid_lot(lot):
                    r['failed_rules'] += (['R17'] if r['screen_spread'] > 2 else []) + (['R18'] if not valid_lot(lot) else [])
                    repository.audit(d, s, 'FILTER_REJECT', r)
                    continue
                fp, oi = futures_metrics(g, d, cal, fut)
                r.update(futures_symbol=str(fut.trading_symbol), futures_change=fp, futures_oi_change=oi)
                if fp <= 0 or oi < 2:
                    r['failed_rules'].append('R16')
                    repository.audit(d, s, 'FILTER_REJECT', r)
                    continue
                sec = sectors[s]
                r['sector_index'] = sec
                r['sector_change'] = pct(sector_values[sec], daily_series(d, sec, cal).iloc[-1])
                r['sector_up'] = int(r['sector_change'] > 0)
                passed.append(r)
            except Exception as e:
                repository.audit(d, s, 'DATA_REJECT', {'reason': str(e)})
        ranked = rank(passed)
        for r in ranked:
            repository.audit(d, r['symbol'], 'RANKED', r)
        require(now() < at(d, 15, 25), 'Ranking missed entry time')
        selected = ranked[:cap]
        if not selected:
            repository.finish(d, 'NO_TRADE', 'No passing stocks')
            show_stage("Selection", d, dict.fromkeys(VARIANTS, ()))
            return
        repository.record_selection(d, selected)
        show_stage("Selection", d, {
            variant: [(row["symbol"], "Selected") for row in selected] for variant in VARIANTS
        })
        entry_results = {row["symbol"]: "No fill" for row in selected}
        wait_until(at(d, 15, 25))
        filled = 0
        entry_spots = ltp([r['symbol'] for r in selected], 'entry')
        for r in selected:
            if now() >= at(d, 15, 25, 30):
                repository.audit(d, r['symbol'], 'ENTRY_SKIPPED', {'reason': 'Entry window expired'})
                continue
            try:
                require(r['symbol'] in entry_spots and str(atm(specs[r['symbol']][0], entry_spots[r['symbol']]).trading_symbol) == r['contract'], 'Screened contract no longer ATM at entry')
                q, t = g.quote(r['contract'])
                ask = float(q['offer_price'])
                bid = float(q['bid_price'])
                require(t < at(d, 15, 25, 30), 'Late entry quote')
                require(spread(bid, ask) <= 2 and valid_lot(r['lot']) and (float(q['offer_quantity']) >= r['lot']), 'Entry liquidity/spread/lot quantity recheck failed')
                r.update(rule_version=VERSION, entry_spot=entry_spots[r['symbol']], entry_bid=bid, entry_ask=ask, entry_spread=spread(bid, ask), entry_offer_quantity=float(q['offer_quantity']))
                repository.enter(d, nxt, r, t, ask)
                filled += 1
                entry_results[r["symbol"]] = f"Filled | INR {ask:,.2f} x {r['lot']} units"
            except Exception as e:
                repository.audit(d, r['symbol'], 'ENTRY_SKIPPED', {'reason': str(e)})
        repository.finish(d, 'COMPLETE', f'{filled} stock groups filled (five variants each)')

        show_stage("Entry", d, {variant: list(entry_results.items()) for variant in VARIANTS})

    except KeyboardInterrupt:
        repository.finish(d, 'INTERRUPTED', 'Engine stopped during the afternoon window')
        raise
    except Exception as e:
        repository.finish(d, 'ERROR', str(e))
        raise
    finally:
        subscriptions.close()
        repository.export()
