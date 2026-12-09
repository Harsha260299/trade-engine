"""Offline verification of the Groww subscription, consumers and REST budget."""
import time
from datetime import date, timedelta
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd

from core import scheduler
from execution import closing_strength_execution, option_execution
from market_data import live_feed
from market_data.closing_strength_data import ClosingData, at
from market_data.groww_client import LiveRateLimiter
from market_data.live_feed import Instrument, LiveFeed, SdkFeed
from market_data.option_feed import watch_options
from market_data.quote_manager import option_ltps
from risk.profiles import NO_STOP


DAY = date(2026, 12, 9)
START = at(DAY, 9, 15)
OPTION = ("NSE", "FNO", "42")
STOCK = ("NSE", "CASH", "42")
INDEX = ("NSE", "CASH", "NIFTY")
OTHER_INDEX = ("BSE", "CASH", "42")
MASTER = pd.DataFrame([
    (*OPTION, "OPTION", "CE"), (*STOCK, "STOCK", "EQ"), (*INDEX, "NIFTY", "IDX"),
], columns=["exchange", "segment", "exchange_token", "trading_symbol", "instrument_type"])


class SimulatedTransport:
    def __init__(self):
        self.connected = True
        self.closed = False
        self.subscriptions = {}
        self.calls = []
        self.payloads = {}

    def change(self, kind, keys, subscribe, callback):
        self.calls.append((kind, tuple(keys), subscribe))
        for key in keys:
            if subscribe:
                self.subscriptions[kind, key] = callback
            else:
                del self.subscriptions[kind, key]

    def read(self, kind, key):
        return self.payloads[kind, key]

    def emit(self, kind, key, stamp, **fields):
        exchange, segment, token = key
        self.payloads[kind, key] = {"tsInMillis": stamp.timestamp() * 1000, **fields}
        self.subscriptions[kind, key]({"exchange": exchange, "segment": segment, "feed_key": token})

    def close(self):
        self.closed = True
        self.connected = False


class LiveFeedTests(TestCase):
    def setUp(self):
        self.stop_patch = patch.object(scheduler, "_stop", Event())
        self.stop_patch.start()
        self.addCleanup(self.stop_patch.stop)
        self.log_patch = patch.object(live_feed, "log")
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.client = Mock(SEGMENT_FNO="FNO")
        self.opened = []

        def open_feed(_client):
            self.opened.append(SimulatedTransport())
            return self.opened[-1]

        self.client.feed = LiveFeed(self.client, open_feed=open_feed)
        self.addCleanup(self.client.feed.close)
        self.data = ClosingData(self.client)
        self.data.master_day = DAY
        self.data.master_table = MASTER

    def wait_for(self, condition):
        end = time.monotonic() + 4
        while not condition() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(condition(), "Subscription worker did not reach expected state")

    def test_one_transport_feeds_options_watch_and_scheduled_batches(self):
        stamp = START + timedelta(seconds=1)
        with (
            self.data.watch(DAY, ["STOCK", "NIFTY", "UNRESOLVED"]) as cash,
            watch_options(self.client, DAY, ["OPTION", "OPTION"], since=START, table=MASTER) as options,
            self.data.watch(DAY, ["OPTION"], segment="FNO", depth=True) as closing,
            self.client.feed.watch(prices={"BSE INDEX": Instrument(OTHER_INDEX, index=True)}) as bse,
            patch.object(live_feed, "now", return_value=stamp),
        ):
            self.wait_for(lambda: len(self.opened) == 1 and len(self.opened[0].subscriptions) == 5)
            transport = self.opened[0]
            transport.emit("ltp", STOCK, stamp, ltp=102)
            transport.emit("index", INDEX, stamp, value=23000)
            transport.emit("index", OTHER_INDEX, stamp, value=81000)
            transport.emit("ltp", OPTION, stamp, ltp=80)
            transport.emit("depth", OPTION, stamp, buyBook={"0": {"price": 79, "qty": 50}})
            self.assertEqual(options.events.get_nowait(), ("OPTION", stamp, "ltp", 80))
            self.assertEqual(closing.prices(["OPTION"])["OPTION"].value, 80)
            self.assertEqual(bse.prices(["BSE INDEX"])["BSE INDEX"].value, 81000)
            values, metadata = self.data.ltp(cash, ["STOCK", "NIFTY", "UNRESOLVED"])
            self.assertEqual(values, {"STOCK": 102, "NIFTY": 23000})
            self.assertEqual(metadata["STOCK"], {"ltp": 102, "tsInMillis": int(stamp.timestamp() * 1000),
                                                "status": "fresh"})
            self.assertEqual(metadata["UNRESOLVED"]["status"], "missing")
            calls = list(transport.calls)
            with self.data.watch(DAY, ["OPTION"], segment="FNO"):
                self.data.ltp(cash, ["STOCK", "NIFTY"])
            self.assertEqual(transport.calls, calls)
            self.client.get_ltp.assert_not_called()

    def test_startup_stale_and_reconnect_keep_timestamp_and_restore_union(self):
        with self.data.watch(DAY, ["STOCK", "NIFTY"]) as cash:
            self.wait_for(lambda: self.opened and len(self.opened[0].subscriptions) == 2)
            initial = self.opened[0]
            self.assertEqual(cash.prices(["STOCK"], as_of=START)["STOCK"].status, "missing")
            initial.emit("ltp", STOCK, START, ltp=100)
            initial.emit("ltp", STOCK, START - timedelta(seconds=1), ltp=30)
            stale = cash.prices(["STOCK"], as_of=START + timedelta(seconds=31))["STOCK"]
            self.assertEqual((stale.status, stale.stamp, stale.value), ("stale", START, 100))

            initial.connected = False
            self.assertEqual(cash.prices(["STOCK"], as_of=START)["STOCK"].status, "stale")
            initial.closed = True
            self.wait_for(lambda: len(self.opened) == 2 and len(self.opened[1].subscriptions) == 2)
            replacement = self.opened[1]
            self.assertEqual(set(replacement.subscriptions), {("ltp", STOCK), ("index", INDEX)})
            self.assertEqual(cash.prices(["STOCK"], as_of=START)["STOCK"].status, "stale")
            initial.emit("ltp", STOCK, START, ltp=110)
            replacement.emit("ltp", STOCK, START, ltp=112)
            self.assertEqual(cash.prices(["STOCK"], as_of=START)["STOCK"].value, 112)
            self.assertEqual(cash.prices(["STOCK"], as_of=START)["STOCK"].status, "fresh")
            self.client.get_ltp.assert_not_called()

    def test_combined_subscription_cap_and_watchlist_delta(self):
        prices = {str(n): Instrument(("NSE", "CASH", str(n))) for n in range(1001)}
        with self.client.feed.watch(prices=prices) as first:
            self.wait_for(lambda: self.opened and len(self.opened[0].subscriptions) == 1000)
            transport = self.opened[0]
            self.assertEqual(self.client.feed.overflow, 1)
            with self.data.watch(DAY, ["OPTION"], segment="FNO") as other:
                first.close()
                self.wait_for(lambda: set(transport.subscriptions) == {("ltp", OPTION)})
                self.assertEqual(other.prices(["OPTION"])["OPTION"].status, "missing")
            self.assertEqual(len(self.opened), 1)

    def test_transient_reconnect_keeps_the_sdk_subscriptions(self):
        with self.data.watch(DAY, ["STOCK"]) as watch:
            self.wait_for(lambda: self.opened and ("ltp", STOCK) in self.opened[0].subscriptions)
            transport = self.opened[0]
            transport.emit("ltp", STOCK, START, ltp=100)
            transport.connected = False
            self.wait_for(lambda: self.client.feed.prices[STOCK].status == "stale")
            transport.connected = True
            stamp = START + timedelta(seconds=1)
            transport.emit("ltp", STOCK, stamp, ltp=101)
            self.assertEqual(watch.prices(["STOCK"], as_of=stamp)["STOCK"].status, "fresh")
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(self.opened), 1)

    def test_options_monitor_processes_a_streamed_stop_without_rest_ltp(self):
        stamp = START + timedelta(seconds=1)
        state = {"OPTION": {"sl": 90, "open_bid": None, "hit": None}}
        with watch_options(self.client, DAY, state, since=START, table=MASTER) as watch:
            self.wait_for(lambda: self.opened and len(self.opened[0].subscriptions) == 2)
            transport = self.opened[0]
            transport.emit("depth", OPTION, stamp, buyBook={"0": {"price": 100, "qty": 50}})
            transport.emit("ltp", OPTION, stamp, ltp=89)
            track = Mock()
            end = at(DAY, 10, 0)
            with (
                patch.object(option_execution.sel, "now",
                             side_effect=[stamp, stamp, stamp, stamp, end, stamp]),
                patch.object(option_execution, "time", SimpleNamespace(monotonic=lambda: 0)),
                patch.object(option_execution, "wait_until"),
                patch.object(option_execution.sel, "log"),
            ):
                option_execution.watch_option_exits(self.client, watch, DAY, state, Mock(), track,
                                                    stop_contracts={"OPTION"})
            track.assert_called_once_with("OPTION", 89)
            self.assertEqual(state["OPTION"]["hit"]["trigger_source"], "stream")
            self.assertEqual(state["OPTION"]["last_feed_ltp_at"], stamp.isoformat())
            self.client.get_ltp.assert_not_called()

    def test_closing_watch_consumes_streamed_bid_and_timestamped_price(self):
        stamp = at(DAY, 10, 0)
        due = [{"contract": "OPTION", "symbol": "STOCK", "strategy": NO_STOP, "entry": 100,
                "lot": 50, "details": "{}"}]
        repository = Mock()
        repository.due.return_value = []
        with self.data.watch(DAY, ["OPTION"], segment="FNO", depth=True) as watch:
            self.wait_for(lambda: self.opened and len(self.opened[0].subscriptions) == 2)
            self.opened[0].emit("ltp", OPTION, stamp, ltp=103)
            self.opened[0].emit("depth", OPTION, stamp, buyBook={"0": {"price": 102, "qty": 50}})
            with (
                patch.object(closing_strength_execution, "now", return_value=stamp),
                patch.object(closing_strength_execution, "wait_until_time"),
                patch.object(closing_strength_execution, "show_stage"),
            ):
                closing_strength_execution.watch_exits(
                    self.data, watch, DAY, at(DAY, 10, 10), repository, due, ["OPTION"])
        result = repository.close_trade.call_args.args
        self.assertEqual(result[3:], (stamp, 102, "TIME_EXIT"))
        self.assertEqual(result[1]["exit_feed_ltp"],
                         {"ltp": 103, "tsInMillis": int(stamp.timestamp() * 1000), "status": "fresh"})
        self.client.get_ltp.assert_not_called()
        self.client.get_quote.assert_not_called()


class RestBudgetTests(TestCase):
    def test_rolling_second_and_minute_limits(self):
        limiter = LiveRateLimiter()
        clock = SimpleNamespace(tick=0)
        with (
            patch("market_data.groww_client.time.monotonic", side_effect=lambda: clock.tick),
            patch.object(scheduler, "_stop", Event()),
        ):
            for second in range(30):
                clock.tick = second
                self.assertTrue(all(limiter.acquire(background=True) for _ in range(10)))
                self.assertFalse(limiter.acquire(background=True))
            clock.tick = 59
            self.assertFalse(limiter.acquire(background=True))
            clock.tick = 60
            self.assertTrue(limiter.acquire(background=True))

    def test_rest_fallback_stays_in_segment_batches_without_quote_fanout(self):
        client = Mock(SEGMENT_FNO="FNO")
        client.get_ltp.side_effect = ValueError("unavailable")
        options = [str(n) for n in range(101)]
        with patch("market_data.quote_manager.log"):
            self.assertEqual(option_ltps(client, options), {})
        self.assertEqual([len(call.kwargs["exchange_trading_symbols"])
                          for call in client.get_ltp.call_args_list], [50, 50, 1])
        self.assertTrue(all(call.kwargs["segment"] == "FNO" and call.kwargs["timeout"] == 2
                            for call in client.get_ltp.call_args_list))
        client.get_quote.assert_not_called()


class SdkContractTests(TestCase):
    def test_real_sdk_subscription_metadata_and_topic_decoder(self):
        from growwapi.groww.proto.stocks_socket_response_pb2 import StocksSocketResponseProtoDto

        callbacks = {}
        transport = Mock(_socket=SimpleNamespace(is_connected=True, is_closed=False))
        transport.consume_thread.is_alive.return_value = False
        transport.is_subscribed.side_effect = callbacks.__contains__
        transport.subscribe_topic.side_effect = lambda topic: callbacks.setdefault(topic, True)
        transport.unsubscribe_topic.side_effect = callbacks.pop
        api = Mock()
        api.generate_socket_token.return_value = {"token": "mock", "subscriptionId": "mock"}
        api._request_post = Mock()
        with patch("growwapi.groww.feed.NatsClient", return_value=transport):
            adapter = SdkFeed(SimpleNamespace(api=api))
        self.addCleanup(adapter.close)
        received = {}
        adapter.change("ltp", [OPTION], True,
                       lambda meta: received.update(meta=meta, data=adapter.read("ltp", OPTION)))
        message = StocksSocketResponseProtoDto()
        message.stockLivePrice.ltp = 101
        message.stockLivePrice.tsInMillis = START.timestamp() * 1000
        adapter.feed._update_feed_data(next(iter(callbacks)), message.SerializeToString())
        self.assertEqual(received["meta"]["feed_key"], "42")
        self.assertEqual(received["data"]["ltp"], 101)
        adapter.change("ltp", [OPTION], False, None)
        self.assertFalse(callbacks)
