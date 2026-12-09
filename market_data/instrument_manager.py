"""Cached Groww instrument master and option contract selection."""
import os
from threading import Lock

from config.settings import OUT_DIR
from market_data.groww_client import retry
from market_data.live_feed import Instrument

master_lock = Lock()


def _instruments(groww, today):
    """Groww instrument table, downloaded once per day and cached."""
    import pandas as pd
    cache = OUT_DIR / f"instruments_{today}.pkl"
    if cache.exists():
        return pd.read_pickle(cache)
    table = retry(lambda: groww.get_all_instruments(), "instruments")
    OUT_DIR.mkdir(exist_ok=True)
    temp = cache.with_suffix(".tmp")
    try:
        table.to_pickle(temp)
        os.replace(temp, cache)
    finally:
        temp.unlink(missing_ok=True)
    return table


def instruments(groww, today):
    with master_lock:
        return _instruments(groww, today)


def feed_instruments(table, segment, symbols, *, exchange="NSE"):
    """Resolve trading symbols through the daily master, including indices."""
    matches = table.loc[(table.exchange == exchange) & (table.segment == segment)
                        & table.trading_symbol.isin(symbols)].dropna(subset=["exchange_token"])
    result = {}
    for row in matches.itertuples():
        token = str(row.exchange_token).strip()
        if token:
            result[row.trading_symbol] = Instrument(
                (exchange, segment, token), row.instrument_type == "IDX")
    return result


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


def session_future(table, today):
    """One liquid NSE future to confirm the derivatives session is trading."""
    futures = table[(table["exchange"] == "NSE") & (table["segment"] == "FNO")
                    & (table["underlying_symbol"] == "RELIANCE")
                    & (table["trading_symbol"].str.endswith("FUT", na=False))
                    & (table["expiry_date"].astype(str).str[:10] >= str(today))]
    if not futures.empty:
        return futures.sort_values("expiry_date").iloc[0]["trading_symbol"]
    return None
