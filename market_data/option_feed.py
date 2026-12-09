"""Options watch registration and streamed book normalization."""
from market_data.instrument_manager import feed_instruments, instruments


def watch_options(groww, today, symbols, *, since, table=None):
    if table is None:
        table = instruments(groww, today)
    contracts = feed_instruments(table, "FNO", symbols)
    return groww.feed.watch(prices=contracts, depth=contracts, events=True, since=since)


def depth_book(data):
    """Convert streamed depth to the same bid/ask fields as a REST quote."""
    def side(levels, reverse):
        orders = [(float(level["price"]), float(level["qty"]))
                  for level in (levels or {}).values()
                  if float(level["price"]) > 0 and float(level["qty"]) > 0]
        return sorted(orders, reverse=reverse)[:5]

    bids = side(data.get("buyBook"), reverse=True)
    asks = side(data.get("sellBook"), reverse=False)
    return {
        "bid": bids[0][0] if bids else None,
        "bid_qty": bids[0][1] if bids else None,
        "bid5": sum(qty for _, qty in bids) if bids else None,
        "ask": asks[0][0] if asks else None,
        "ask_qty": asks[0][1] if asks else None,
        "ask5": sum(qty for _, qty in asks) if asks else None,
    }
