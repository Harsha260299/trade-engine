"""Groww option LTP and market depth subscriptions for the exit window."""
import asyncio
from datetime import datetime
from queue import Queue
from threading import Event, Thread

import btst_select as sel


class OptionFeed:
    """Copy each update into a queue before the SDK replaces its snapshot."""

    def __init__(self, groww, today, symbols):
        self.events = Queue()
        self.stopped = Event()
        self.subscribed = set()
        self.transport = None
        Thread(target=self._run, args=(groww, today, symbols), daemon=True).start()

    @property
    def connected(self):
        transport = self.transport
        return transport is not None and transport._socket.is_connected

    def _run(self, groww, today, symbols):
        feed = None
        try:
            from growwapi import GrowwFeed

            table = sel.instruments(groww, today)
            matches = table[(table["exchange"] == "NSE") & (table["segment"] == "FNO")
                            & table["trading_symbol"].isin(symbols)]
            by_token = {str(row.exchange_token): row.trading_symbol
                        for row in matches.dropna(subset=["exchange_token"]).itertuples()
                        if str(row.exchange_token).strip()}
            if not by_token or self.stopped.is_set():
                return
            feed = GrowwFeed(groww)
            self.transport = feed._nats_client
            if self.stopped.is_set():
                return

            instruments = [{"exchange": "NSE", "segment": "FNO", "exchange_token": token}
                           for token in by_token]

            def receive(meta, get_data, kind):
                if self.stopped.is_set():
                    return
                try:
                    token = str(meta["feed_key"])
                    data = get_data()["NSE"]["FNO"][token]
                    stamp = datetime.fromtimestamp(float(data["tsInMillis"]) / 1000, sel.IST)
                    payload = float(data["ltp"]) if kind == "ltp" else depth_book(data)
                    symbol = by_token[token]
                except (KeyError, TypeError, ValueError, OverflowError, OSError, RuntimeError):
                    # SDK getters can race with subscription setup. Missing data
                    # will be covered by the REST fallback.
                    return
                if not self.stopped.is_set():
                    self.events.put((symbol, stamp, kind, payload))

            feed.subscribe_market_depth(
                instruments, lambda meta: receive(meta, feed.get_market_depth, "depth"))
            feed.subscribe_ltp(
                instruments, lambda meta: receive(meta, feed.get_ltp, "ltp"))
            self.subscribed = set(by_token.values())
            sel.log(f"Groww option feed subscribed for {len(self.subscribed)}/{len(symbols)} contracts")
            self.stopped.wait()
        except Exception as error:
            sel.log(f"Groww option feed unavailable ({type(error).__name__}); using REST fallback")
        finally:
            self.subscribed = set()
            if feed is not None:
                self._close_transport(feed)

    def close(self):
        self.stopped.set()

    def _close_transport(self, feed):
        # The Groww SDK starts its own daemon thread and has no public close.
        transport, self.transport = self.transport, None
        try:
            closed = asyncio.run_coroutine_threadsafe(transport._socket.close(), transport._loop)
            closed.result(timeout=5)
            transport._loop.call_soon_threadsafe(transport._loop.stop)
            transport.consume_thread.join(timeout=5)
            if not transport.consume_thread.is_alive():
                transport._loop.close()
                type(feed)._nats_clients.pop(feed._client_key, None)
        except Exception as error:
            sel.log(f"Groww option feed cleanup failed ({type(error).__name__})")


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
