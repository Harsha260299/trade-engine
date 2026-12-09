"""Offline integration checks for the shared paper-trading workflow."""
import json
import os
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, PropertyMock, patch

import pandas as pd

from core import closing_lifecycle, option_lifecycle, scheduler, trading_engine
from execution import closing_strength_execution as exit_execution
from execution.option_execution import entry as option_entry
from market_data.closing_strength_data import at
from market_data.groww_client import Client
from market_data.live_feed import Reading
from market_data.quote_manager import quote, stream_book
from risk.profiles import FIXED_STOP, NO_STOP, VARIANTS
from storage.closing_trade_repository import ClosingTradeRepository
from strategies.closing_strength import strategy


class FakeClosingData:
    def __init__(self, day, market_clock):
        self.day = day
        self.clock = market_clock
        self.client = SimpleNamespace(api=object())

    def master(self, day):
        expiry = day + timedelta(days=20)
        return pd.DataFrame([
            {"underlying_symbol": "TEST", "instrument_type": "CE", "expiry": expiry,
             "strike_price": 100, "lot_size": 50, "exchange_token": "123", "trading_symbol": "TEST-CE"},
            {"underlying_symbol": "TEST", "instrument_type": "FUT", "expiry": expiry,
             "strike_price": 0, "lot_size": 50, "exchange_token": "124", "trading_symbol": "TEST-FUT"},
        ])

    def watch(self, _day, _symbols, *, segment="CASH", prices=True, depth=False):
        return nullcontext(self.depth_watch if depth else None)

    def ltp(self, _watch, symbols):
        tick = Reading(100, self.clock.stamp, "fresh")
        return ({symbol: tick.value for symbol in symbols},
                {symbol: tick.price_fields() for symbol in symbols})

    def quote(self, symbol, segment="FNO"):
        if segment == "CASH":
            return {"last_price": 100, "ohlc": {"low": 90, "high": 101}}, self.clock.stamp
        return {"bid_price": 99, "offer_price": 100, "offer_quantity": 100}, self.clock.stamp

    def candles(self, *_):
        return pd.DataFrame({"close": [98, 100]}, index=[at(self.day, 14, 10), at(self.day, 15, 10)])


class PaperEngineTests(TestCase):
    def test_no_argument_run_keeps_existing_options_schedule(self):
        with patch.object(trading_engine, "run_engine") as run_engine:
            trading_engine.main([])

        self.assertEqual(run_engine.call_args.args[0], ("options",))

    def test_live_rest_endpoints_share_limiter_and_keep_quote_timeout(self):
        api = Mock(EXCHANGE_NSE="NSE")
        with (
            patch.dict(os.environ, {"GROWW_ACCESS_TOKEN": "test"}, clear=True),
            patch("dotenv.load_dotenv"),
            patch.object(Client, "refresh"),
            patch.object(Client, "api", new_callable=PropertyMock, return_value=api),
            patch.object(scheduler, "_stop", Event()),
        ):
            client = Client()
            with patch.object(client._limiter, "acquire", return_value=True) as acquire:
                client.get_ltp(segment="CASH", exchange_trading_symbols=("NSE_TEST",))
                acquire.assert_called_once_with(background=False)
                api.get_ltp.assert_called_once_with(segment="CASH", exchange_trading_symbols=("NSE_TEST",))
                quote(client, "FNO", "TEST-CE", attempts=1, timeout=4)
                client.get_ohlc(segment="CASH", exchange_trading_symbols=("NSE_TEST",))
                self.assertEqual(acquire.call_count, 3)
                api.get_quote.assert_called_once_with(
                    exchange="NSE", segment="FNO", trading_symbol="TEST-CE", timeout=4,
                )

    def test_options_resume_due_exits_before_sync_or_preparation(self):
        day = date(2026, 12, 3)
        memo = option_lifecycle.Memo()
        groww = object()
        row = {"ATM CE exit reason": "", "ATM CE entry premium (3:25 PM)": "100", "Exit date": str(day)}
        with (
            patch.object(scheduler, "_stop", Event()),
            patch.object(option_lifecycle.sel, "now", return_value=at(day, 9, 5)),
            patch.object(option_lifecycle.sel, "prepare") as prepare,
            patch.object(option_lifecycle.sel, "log"),
            patch.object(option_lifecycle, "clock", return_value="09:05:00"),
            patch.object(option_lifecycle, "read_log", return_value=[row]),
            patch.object(option_lifecycle, "show_open_trades") as opening,
            patch.object(option_lifecycle, "publish_trailing_results", return_value=False),
            patch.object(option_lifecycle, "exit_trades", return_value=None) as exit_trades,
            patch.object(option_lifecycle, "sync") as sync,
        ):
            option_lifecycle.step(groww, memo)

        exit_trades.assert_called_once_with(groww, memo.trailing)
        opening.assert_called_once_with(day, [row])
        sync.assert_not_called()
        prepare.assert_not_called()

    def test_options_syncs_once_after_saving_the_trailing_comparison(self):
        day = date(2026, 12, 3)
        memo = option_lifecycle.Memo()
        memo.open_inventory_day = memo.trailing_resume_day = day
        groww = object()
        events = Mock()
        events.publish.side_effect = [False, True, False]
        with (
            patch.object(scheduler, "_stop", Event()),
            patch.object(option_lifecycle.sel, "now", return_value=at(day, 11, 0)),
            patch.object(option_lifecycle.sel, "log") as log,
            patch.object(option_lifecycle.sel, "load_prepared",
                         return_value={"last_candle": "2026-12-02"}),
            patch.object(option_lifecycle, "clock", return_value="11:00:00"),
            patch.object(option_lifecycle, "read_log", return_value=[]),
            patch.object(option_lifecycle, "publish_trailing_results", events.publish),
            patch.object(option_lifecycle, "sync", events.sync),
            patch.object(option_lifecycle, "prepared", return_value=True),
            patch.object(option_lifecycle, "status", return_value={}),
            patch.object(type(memo.trailing), "active", new_callable=PropertyMock) as active,
        ):
            active.return_value = True
            option_lifecycle.step(groww, memo)
            events.sync.assert_not_called()
            active.return_value = False
            option_lifecycle.step(groww, memo)
            option_lifecycle.step(groww, memo)
        self.assertEqual([event[0] for event in events.mock_calls], ["publish", "publish", "sync", "publish"])
        history_messages = [call.args[0] for call in log.call_args_list if "prepared.json" in call.args[0]]
        self.assertEqual(len(history_messages), 1)
        self.assertIn("completed daily candles through 2026-12-02", history_messages[0])
        self.assertIn("Today's (2026-12-03) one-minute candles will be fetched", history_messages[0])

    def test_options_avoid_duplicate_entry_when_trade_log_has_today(self):
        day = date(2026, 12, 3)
        with (
            patch("execution.option_execution.sel.now", return_value=at(day, 15, 20)),
            patch("execution.option_execution.read_log", return_value=[{"Entry date": str(day)}]),
            patch("execution.option_execution.pooled.entry_plan", return_value={"fills": []}),
            patch("execution.option_execution.sel.instruments") as instruments,
            self.assertRaisesRegex(SystemExit, "Today's entries already exist"),
        ):
            option_entry(object())
        instruments.assert_not_called()

    def test_pooled_entry_window_runs_without_legacy_daily_preparation(self):
        day = date(2026, 12, 9)
        memo = option_lifecycle.Memo()
        memo.sync_due = False
        memo.open_inventory_day = day
        client = object()
        with (
            patch.object(option_lifecycle.sel, "now", return_value=at(day, 15, 15)),
            patch.object(option_lifecycle.sel, "prepare") as prepare,
            patch.object(option_lifecycle, "clock", return_value="15:15:00"),
            patch.object(option_lifecycle, "read_log", return_value=[]),
            patch.object(option_lifecycle, "publish_trailing_results", return_value=False),
            patch.object(option_lifecycle, "prepared", return_value=False),
            patch.object(option_lifecycle, "status", return_value={}),
            patch.object(option_lifecycle, "set_status"),
            patch.object(option_lifecycle, "entry") as entry,
        ):
            option_lifecycle.step(client, memo)
        entry.assert_called_once_with(client, run_legacy=False)
        prepare.assert_not_called()

    def test_blocking_window_does_not_hold_up_another_worker(self):
        active = Event()
        peer_ran = Event()
        observed_peer = []

        def opening_watch():
            active.set()
            observed_peer.append(peer_ran.wait(timeout=1))
            return 60

        def equity_exit():
            if active.wait(timeout=1):
                peer_ran.set()
            scheduler.request_stop()
            return 60

        with patch.object(scheduler, "_stop", Event()):
            scheduler.run_workers({"opening-watch": opening_watch, "equity-exit": equity_exit})

        self.assertEqual(observed_peer, [True])

    def test_shared_launcher_passes_one_client_to_all_workers(self):
        client = Mock()
        options, closing, cash, status = Mock(), Mock(), Mock(), Mock()
        with (
            patch.object(trading_engine, "connect", return_value=client) as connect,
            patch.object(trading_engine, "option_lock", return_value=nullcontext()),
            patch.object(trading_engine, "closing_lock", return_value=nullcontext()),
            patch.object(trading_engine.Journal, "lock", return_value=nullcontext()),
            patch.object(trading_engine, "OptionsLifecycle", return_value=options) as make_options,
            patch.object(trading_engine, "ClosingLifecycle", return_value=closing) as make_closing,
            patch.object(trading_engine, "CashEquityStrategy", return_value=cash) as make_cash,
            patch.object(trading_engine, "MinuteStatus", return_value=status) as make_status,
            patch.object(trading_engine, "run_workers") as run_workers,
            patch.object(trading_engine, "keep_awake"),
            patch.object(trading_engine, "log"),
        ):
            trading_engine.main(["run", "--provider-adjusted", "--strategy", "options",
                                 "--strategy", "closing-strength", "--strategy", "cash-equity"])
        connect.assert_called_once_with()
        make_options.assert_called_once_with(client)
        make_closing.assert_called_once_with(client)
        self.assertIs(make_cash.call_args.args[0], client)
        make_status.assert_called_once_with(("options", "closing-strength", "cash-equity"), options)
        run_workers.assert_called_once_with(
            {"options": options.tick, "closing-strength": closing.tick, "cash-equity": cash.tick,
             "minute-status": status.tick, "minute-sheet": status.sync_tick},
            on_start=options.start,
        )
        options.close.assert_called_once_with()
        client.close.assert_called_once_with()

    def test_closing_schedule_persists_entries_and_resumes_after_restart(self):
        day = date(2026, 12, 3)
        next_day = day + timedelta(days=1)
        market_clock = SimpleNamespace(stamp=at(day, 8, 0))
        data = FakeClosingData(day, market_clock)
        feed = Mock()
        data.depth_watch = feed
        snapshot = at(day, 15, 15)
        feed.get_market_depth.return_value = {
            "NSE": {"FNO": {"123": {"tsInMillis": snapshot.timestamp() * 1000,
                                  "buyBook": {"0": {"price": 99, "qty": 100}},
                                  "sellBook": {"0": {"price": 100, "qty": 100}}}}}
        }
        row = {"symbol": "TEST", "ltp": 100, "failed_rules": [], "relative_return": 1.0,
               "close_location": 0.9, "rvol": 2.0, "macd_rising": 1}
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "calendar.json").write_text(json.dumps({
                "verified": True, "start": "2026-01-01", "through": "2026-12-31", "holidays": [],
            }), encoding="utf-8")

            def wait_until(stamp):
                market_clock.stamp = max(stamp, market_clock.stamp)

            with (
                patch.object(closing_lifecycle, "STATE", directory),
                patch.object(closing_lifecycle, "DATA", directory),
                patch.object(closing_lifecycle, "now", side_effect=lambda: market_clock.stamp),
                patch.object(closing_lifecycle, "ClosingTradeRepository",
                             side_effect=lambda: ClosingTradeRepository(directory)),
                patch.object(closing_lifecycle, "ClosingData", return_value=data),
                patch.object(closing_lifecycle, "prepare", return_value=True) as prepare,
                patch.object(strategy, "now", side_effect=lambda: market_clock.stamp),
                patch.object(strategy, "wait_until", side_effect=wait_until),
                patch.object(strategy, "inputs", return_value=({"TEST"}, ["TEST"], {"TEST": "SECTOR"})),
                patch.object(strategy, "events", return_value=set()),
                patch.object(strategy, "daily_series", return_value=pd.Series([94, 95])),
                patch.object(strategy, "partial_daily", return_value=pd.Series([95] * 20)),
                patch.object(strategy, "completed", side_effect=lambda frame, *_: frame),
                patch.object(strategy, "equity_metrics", return_value=row),
                patch.object(strategy, "futures_metrics", return_value=(1.5, 3.0)),
            ):
                lifecycle = closing_lifecycle.ClosingLifecycle(data.client)
                lifecycle.tick()
                prepare.assert_called_once()
                market_clock.stamp = at(day, 15, 5)
                lifecycle.tick()
                with ClosingTradeRepository(directory) as repository:
                    entries = repository.due(next_day)
                    self.assertEqual({r["strategy"] for r in entries}, set(VARIANTS))
                    self.assertEqual({r["entry"] for r in entries}, {100})
                    self.assertEqual({r["entry_ts"] for r in entries}, {at(day, 15, 25).isoformat()})
                    self.assertFalse(repository.can_start(day))

                # Recreate the lifecycle. Its morning work must come from SQLite.
                market_clock.stamp = at(next_day, 9, 16)
                opening = at(next_day, 9, 15).timestamp() * 1000
                feed.prices.side_effect = feed.depth.side_effect = (
                    lambda symbols, **_: dict.fromkeys(symbols, Reading()))
                data.quote = Mock(side_effect=[
                    ({"last_trade_time": opening, "ohlc": {"open": 90},
                      "bid_price": 89, "bid_quantity": 1}, at(next_day, 9, 16)),
                    ({"bid_price": 92, "bid_quantity": 50}, at(next_day, 9, 16, 2)),
                    ({"bid_price": 100, "bid_quantity": 50}, at(next_day, 10, 0)),
                ])

                def advance(_):
                    market_clock.stamp = (at(next_day, 9, 16, 2) if market_clock.stamp < at(next_day, 9, 16, 2)
                                          else at(next_day, 10, 0))

                with (
                    patch.object(exit_execution, "now", side_effect=lambda: market_clock.stamp),
                    patch.object(exit_execution, "wait_until_time", side_effect=wait_until),
                    patch.object(exit_execution, "wait_or_stop", side_effect=advance),
                ):
                    closing_lifecycle.ClosingLifecycle(data.client).tick()

            with ClosingTradeRepository(directory) as repository:
                self.assertFalse(repository.has_unclosed())
                results = {r["strategy"]: r for r in repository.db.execute("SELECT * FROM trades")}
                self.assertEqual(results[FIXED_STOP]["reason"], "OPENING_GAP_SL")
                self.assertEqual(results[FIXED_STOP]["exit"], 92)
                self.assertEqual(results[NO_STOP]["reason"], "TIME_EXIT")
                self.assertEqual(results[NO_STOP]["exit"], 100)
                self.assertTrue((directory / "trades.csv").is_file())

    def test_stale_depth_has_no_paper_fill(self):
        cutoff = at(date(2026, 12, 3), 15, 15)
        stamp = (cutoff - timedelta(seconds=31)).timestamp() * 1000
        depth = {"NSE": {"FNO": {"123": {"tsInMillis": stamp}}}}
        with self.assertRaisesRegex(ValueError, "stale"):
            stream_book(depth, "123", cutoff)
