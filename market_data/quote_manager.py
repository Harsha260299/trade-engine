"""Groww quote and option depth normalization."""
from datetime import datetime, timedelta

from config.options import CASH_AUCTION_MATCHING, CASH_AUCTION_START, CASH_AUCTION_V2, EXIT_START
from config.settings import IST
from core.scheduler import stopped
from market_data.clock import log, now
from market_data.groww_client import Client, retry


def request_quote(groww, segment, symbol, timeout=None, *, background=False):
    """Fetch one quote, allowing the caller to handle Groww errors."""
    if background and stopped():
        return None
    params = dict(exchange=groww.EXCHANGE_NSE, segment=segment,
                  trading_symbol=symbol, timeout=timeout)
    try:
        if isinstance(groww, Client):
            return groww.request("get_quote", background=background, **params)
        return groww.get_quote(**params)
    except KeyboardInterrupt:
        if not background:
            raise
        return None


def quote(groww, segment, symbol, attempts=3, timeout=None, *, background=False):
    """Live quote with market depth; None if it cannot be fetched."""
    if background and stopped():
        return None

    def call():
        return request_quote(groww, segment, symbol, timeout, background=background)
    try:
        return retry(call, f"quote {symbol}", attempts, client=groww)
    except KeyboardInterrupt:
        if not background:
            raise
        return None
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
        "time": now().strftime("%H:%M:%S"),
    }


def option_ltps(groww, symbols, *, background=False):
    """Bounded REST fallback for the FNO segment."""
    prices = {}
    for start in range(0, len(symbols), 50):
        batch = symbols[start:start + 50]
        try:
            params = dict(segment=groww.SEGMENT_FNO, timeout=2,
                          exchange_trading_symbols=tuple(f"NSE_{s}" for s in batch))
            if isinstance(groww, Client):
                response = groww.request("get_ltp", background=background, **params)
            else:
                response = groww.get_ltp(**params)
            prices.update({k.split("_", 1)[1]: v
                           for k, v in (response or {}).items() if v})
        except Exception as error:
            log(f"batch LTP failed ({type(error).__name__})")
    return prices


def trade_timestamp(response):
    """Read the exchange timestamp, rather than the REST request time."""
    raw = (response or {}).get("last_trade_time")
    try:
        epoch = float(raw)
        return datetime.fromtimestamp(epoch / 1000 if epoch > 1e11 else epoch, IST)
    except (TypeError, ValueError, OverflowError, OSError):
        if isinstance(raw, str):
            try:
                stamp = datetime.fromisoformat(raw)
                return stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)
            except ValueError:
                pass
    return None


def session_confirmed(groww, today, future, *, fresh):
    """Confirm today's cash and derivatives trading from exchange timestamps."""
    if not future:
        return False
    since = datetime.fromisoformat(f"{today}T{EXIT_START}").replace(tzinfo=IST)

    def traded(segment, symbol, *, cash=False):
        stamp = trade_timestamp(quote(groww, segment, symbol, attempts=1, timeout=4))
        observed = now()
        reference = observed
        if (cash and today < CASH_AUCTION_V2
                and CASH_AUCTION_START <= f"{observed:%H:%M:%S}" < CASH_AUCTION_MATCHING):
            # CAS 1.0 stops continuous cash trading for these F&O stocks
            # at 15:15. Futures still trade, so their quote must stay fresh.
            reference = datetime.fromisoformat(f"{today}T{CASH_AUCTION_START}").replace(tzinfo=IST)
        earliest = max(since, reference - timedelta(seconds=90)) if fresh else since
        if stamp is not None and earliest <= stamp <= observed + timedelta(seconds=2):
            return True
        stamp_label = stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp is not None else "unavailable"
        log(f"Session check {segment} {symbol}: last trade {stamp_label} IST, "
                f"needed at or after {earliest:%Y-%m-%d %H:%M:%S} IST")
        return False

    return (traded(groww.SEGMENT_CASH, "RELIANCE", cash=True)
            or traded(groww.SEGMENT_CASH, "HDFCBANK", cash=True)) \
        and traded(groww.SEGMENT_FNO, future)


def spread(entry):
    """Bid-ask spread as a share of the mid price."""
    if entry.get("bid") and entry.get("ask"):
        return (entry["ask"] - entry["bid"]) / ((entry["ask"] + entry["bid"]) / 2)
    return None


def lots(quantity, lot):
    return quantity // lot if quantity and lot else None

def stream_book(raw, token, cutoff, max_age=30):
    """Validate the frozen Closing Strength book and its exchange timestamp."""
    import math

    depth = raw.get("NSE", {}).get("FNO", {}).get(str(token), {})
    stamp = trade_timestamp({"last_trade_time": depth.get("tsInMillis")})
    if stamp is None or not 0 <= (cutoff - stamp).total_seconds() <= max_age:
        raise ValueError("Missing, stale or future market depth")

    def levels(side):
        prices = [(float(level["price"]), float(level["qty"]))
                  for level in (depth.get(side) or {}).values()]
        return [(price, qty) for price, qty in prices
                if math.isfinite(price) and math.isfinite(qty) and price > 0 and qty > 0]

    buys, sells = levels("buyBook"), levels("sellBook")
    if not buys or not sells:
        raise ValueError("Missing two-sided depth")
    bid, bid_qty = max(buys)
    ask, ask_qty = min(sells)
    if ask < bid:
        raise ValueError("Crossed market depth")
    return bid, ask, bid_qty, ask_qty, stamp.isoformat()
