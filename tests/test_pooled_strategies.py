"""Offline checks for the scheduled Pooled Top 5 entry and exit paths."""
from contextlib import ExitStack, nullcontext
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd

from config.cash_equity import SESSION_CLOSE
from core.strategy_registry import OPTION_RULES
from execution import option_execution, pooled_option_execution as pooled
from execution.charges import charges
from market_data.candle_manager import Candle, slots
from market_data.closing_strength_data import at
from market_data.live_feed import Reading
from market_data.market_calendar import next_session, prior_sessions
from storage import trade_repository as trades
from storage.session_journal import read_json
from strategies.momentum import pooled_scan, selection
from strategies.momentum.macd_filters import indicator_state
from strategies.options import pooled_trend


DAY = date(2026, 12, 9)
ENTRY = at(DAY, 15, 25)
SIGNAL = at(DAY, 15, 0)


def master(symbols):
    rows = []
    for index, symbol in enumerate(symbols, 1):
        rows.append(("NSE", "CASH", str(index), symbol, "EQ", symbol, "", "", "", symbol))
        for suffix in ("CE", "PE"):
            rows.append(("NSE", "FNO", f"{index}{suffix}", f"{symbol}-{suffix}", suffix, symbol,
                         "2026-12-29", 100, 100, symbol))
    return pd.DataFrame(rows, columns=["exchange", "segment", "exchange_token", "trading_symbol",
                                       "instrument_type", "underlying_symbol", "expiry_date",
                                       "strike_price", "lot_size", "name"])


def book(stamp, *, bid=99, ask=100, qty=300, status="fresh"):
    return Reading({"buyBook": {"1": {"price": bid, "qty": qty}},
                    "sellBook": {"1": {"price": ask, "qty": qty}}}, stamp, status)


class ReplayFeed:
    def __init__(self, entry_books, final_books=None):
        self.entry_books = entry_books
        self.final_books = final_books if final_books is not None else entry_books
        self.connected = True
        self.depth_reads = []
        self.sizes = []

    def watch(self, *, prices=None, depth=None):
        self.sizes.append((len(prices or {}), len(depth or {})))
        return nullcontext(self)

    def prices(self, symbols):
        return {symbol: Reading(100, ENTRY, "fresh") for symbol in symbols}

    def depth(self, symbols, **_):
        sources = self.entry_books if not self.depth_reads else self.final_books
        self.depth_reads.append(set(symbols))
        return {symbol: sources[symbol] for symbol in symbols}


class PooledStrategiesTests(TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.path = Path(stack.enter_context(TemporaryDirectory()))
        self.client = Mock()
        self.client.feed = ReplayFeed({})
        for item in (
            patch.object(selection, "OUT_DIR", self.path),
            patch.object(selection, "now", return_value=ENTRY),
            patch.object(trades, "LOG_FILE", self.path / "trade_log.csv"),
            patch.object(pooled, "now", return_value=ENTRY),
            patch.object(pooled, "expiry_window_clear", return_value=(True, None)),
            patch.object(pooled, "wait_until_time"),
            patch.object(pooled, "log"),
            patch.object(option_execution, "legacy_entry"),
            patch.object(option_execution, "show_stage"),
            patch.object(option_execution, "show_exits"),
            patch.object(option_execution, "clock", return_value="15:25:00"),
            patch.object(selection, "log"),
        ):
            stack.enter_context(item)

    def run_entry(self, stocks, initial, *, final=None, gaps=None, planned=1):
        self.client.feed = ReplayFeed(initial, final)
        scan = {"signal_at": SIGNAL.isoformat(), "stocks": stocks, "event_exclusions": [],
                "gaps": gaps or {}}
        with (
            patch.object(pooled.pooled_scan, "prepare", return_value=scan) as prepare,
            patch.object(pooled, "instruments", return_value=master([row["symbol"] for row in stocks])),
            patch.object(pooled.cfg, "POOLED_PLANNED_LOTS", planned),
        ):
            option_execution.entry(self.client)
            option_execution.entry(self.client)  # The audit replays the same trade keys.
        prepare.assert_called_once()
        self.client.get_ltp.assert_not_called()
        self.client.get_quote.assert_not_called()
        self.assertFalse(self.client.place_order.called)
        return read_json(pooled.session_path(DAY)), trades.read_log()

    @staticmethod
    def stocks(count):
        return [{"symbol": f"S{n}", "company": f"Example {n}", "universe": "NIFTY 100", "lot_size": 100,
                 "price": 100, "signal_at": SIGNAL.isoformat(), "trend": True, "adx": 45 - n,
                 "relative_volume": 2 - n / 10, "momentum": .05, "A": True, "B": True,
                 "F": True, "rising_adx": True, "index_lead": True} for n in range(count)]

    def test_registry_and_three_picks_at_below_nine_percent(self):
        versions = {strategy.strategy_id: strategy for strategy in OPTION_RULES}
        self.assertTrue(versions["P5"].uses_momentum_filter)
        self.assertEqual(set(pooled_trend.RULES),
                         {sid for sid, strategy in versions.items() if strategy.source == "pooled-trend"})
        stocks = self.stocks(3)
        result, fills = self.run_entry(stocks, {f"S{n}-CE": book(ENTRY) for n in range(3)}, planned=2)
        self.assertEqual({outcome["pick_count"] for outcome in result["strategies"].values()}, {3})
        self.assertEqual(len(fills), 24)
        self.assertEqual(len({row["Trade key"] for row in fills}), 24)
        self.assertEqual({row["Passes momentum filter"] for row in fills}, {"Not applied"})
        self.assertEqual({row["30-day momentum %"] for row in fills}, {"5.00%"})
        self.assertEqual({row["Paper quantity"] for row in fills}, {"200"})
        distinct = {"S0-CE", "S1-CE", "S2-CE"}
        self.assertEqual(self.client.feed.depth_reads, [distinct, distinct])

    def test_variant_uses_full_list_and_backfills_a_failed_final_quote(self):
        stocks = self.stocks(9)
        for n, row in enumerate(stocks):
            row["F"] = n == 6
        for flag in ("A", "B", "F"):
            del stocks[1][flag]
        initial = {f"S{n}-CE": book(ENTRY) for n in range(9)}
        initial["S7-CE"] = book(ENTRY - timedelta(seconds=11), status="stale")
        initial["S8-CE"] = book(ENTRY, ask=115)
        final = {**initial, "S0-CE": book(ENTRY, ask=115)}
        result, fills = self.run_entry(stocks, initial, final=final, gaps={"S1": {"macd": "missing history"}})
        variants = result["strategies"]
        self.assertEqual(variants["P5_TREND"]["picks"], ["S1", "S2", "S3", "S4", "S5"])
        self.assertEqual(variants["P5_TREND"]["liquid_candidate_count"], 7)
        self.assertEqual(variants["P5_TREND_MACD_F"]["picks"], ["S6"])
        self.assertNotIn("S1", variants["P5_TREND_MACD_A"]["picks"])
        self.assertEqual(result["entry_liquidity"]["S7"]["liquidity_decision"], "Stale market depth")
        self.assertEqual(result["final_liquidity"]["S0"]["liquidity_decision"], "Spread exceeds entry cap")
        self.assertEqual(next(row for row in fills if row["Trade key"] == f"{DAY}|S1|P5_TREND")["Pooled rank"], "2")
        scores = {r["Pooled trend score"] for r in fills if r["NSE trade code"] == "S6" and r["Pooled trend score"]}
        self.assertEqual(len(scores), 1)

    def test_valid_zero_pick_session_and_data_outage_are_distinct(self):
        stocks = self.stocks(3)
        result, fills = self.run_entry(stocks, {f"S{n}-CE": book(ENTRY, ask=115) for n in range(3)})
        self.assertFalse(fills)
        self.assertEqual({outcome["status"] for outcome in result["strategies"].values()}, {"No Trade"})
        later = next_session(DAY)
        with patch.object(pooled.pooled_scan, "prepare", side_effect=ValueError("verified event data missing")):
            failure = pooled.entry_plan(self.client, later)
        self.assertEqual({outcome["status"] for outcome in failure["strategies"].values()}, {"Data unavailable"})

    def test_10am_exit_uses_actual_size_and_leaves_unfilled_visible(self):
        stocks = self.stocks(3)
        self.run_entry(stocks, {f"S{n}-CE": book(ENTRY) for n in range(3)}, planned=3)
        exit_day = next_session(DAY)
        cutoff = at(exit_day, 10, 0)
        books = {"S0-CE": book(cutoff, bid=120, ask=145), "S1-CE": book(cutoff, qty=200),
                 "S2-CE": book(cutoff - timedelta(seconds=11), status="stale")}
        self.client.feed = ReplayFeed(books)
        with (
            patch.object(selection, "now", return_value=cutoff),
            patch.object(pooled, "now", return_value=cutoff),
            patch.object(pooled, "instruments", return_value=master([row["symbol"] for row in stocks])),
        ):
            option_execution.exit_trades(self.client, Mock())
        ledger = {row["NSE trade code"]: row for row in trades.read_log()}
        exited = ledger["S0"]
        self.assertEqual(float(exited["ATM CE exit premium (10:00 AM)"]), 120)
        self.assertGreater(float(exited["Exit bid-ask spread %"].strip("%")), 2)
        per_lot = charges(100, 120, 100, lots_traded=3)["Total charges per lot (₹)"]
        self.assertAlmostEqual(float(exited[pooled.TOTAL_FEES]), per_lot * 3, places=3)
        self.assertAlmostEqual(float(exited[pooled.TOTAL_NET]), (2000 - per_lot) * 3, places=3)
        self.assertTrue(all(ledger[s]["ATM CE exit reason"] == pooled.UNFILLED for s in ("S1", "S2")))
        self.assertTrue(all(not ledger[s]["ATM CE exit premium (10:00 AM)"] for s in ("S1", "S2")))
        self.assertEqual(self.client.feed.depth_reads, [set(books)])

    def test_lot_capacity_spread_boundary_and_liquidity_ties(self):
        for count in (1, 2, 3):
            quote = book(ENTRY, bid=99, ask=101, qty=count * 100)
            liquidity = pooled.entry_liquidity(quote, 100, count, 2)
            self.assertEqual(liquidity["liquidity_decision"], "Passed")
            self.assertEqual(liquidity["supports_lots"], [n <= count for n in (1, 2, 3)])
            rejected = pooled.entry_liquidity(quote, 100, count + 1, 2)
            self.assertEqual(rejected["liquidity_decision"], "Insufficient two-sided quantity")
        data = [dict(symbol="B", spread_percent=1, lots_fillable=2, momentum=.50),
                dict(symbol="A", spread_percent=1, lots_fillable=3, momentum=-.01)]
        self.assertEqual([r["symbol"] for r in pooled_trend.ranked(data, "liquidity")], ["A", "B"])
        tied = [{"symbol": symbol, "trend": True, "adx": 25, "relative_volume": 1.5, "momentum": momentum}
                for symbol, momentum in (("A", None), ("C", .04), ("B", .04))]
        self.assertEqual([r["symbol"] for r in pooled_trend.ranked(pooled_trend.with_scores(tied), None)],
                         ["B", "C", "A"])

    def test_scan_fetches_each_pooled_stock_and_assigned_index_once(self):
        symbols = {"S0": ["NIFTY 50", "NIFTY 100"], "S1": ["NIFTY MIDCAP 150"], "SKIP": ["NIFTY 50"]}
        reference = prior_sessions(DAY, 20)
        rows = []
        for day in [*reference, DAY]:
            for stamp in slots(day, SESSION_CLOSE if day != DAY else pooled_scan.CUTOFF):
                close = 100 + len(rows) / 100
                rows.append([stamp.isoformat(), close, close + .1, close - .1, close, 100])
        self.client.get_historical_candles.return_value = {"candles": rows}
        self.client.EXCHANGE_NSE, self.client.SEGMENT_CASH = "NSE", "CASH"
        self.client.CANDLE_INTERVAL_MIN_15 = "15minute"
        with (
            patch.object(pooled_scan, "events", return_value={"SKIP"}),
            patch.object(pooled_scan, "instruments", return_value=master(symbols)),
            patch.object(pooled_scan, "load_universe", return_value=symbols),
            patch.object(pooled_scan, "now", return_value=at(DAY, 15, 12)),
            patch.object(pooled_scan, "wait_or_stop"),
            patch.object(pooled_scan, "log"),
        ):
            result = pooled_scan.prepare(self.client, DAY, deadline=ENTRY)
            self.assertEqual(pooled_scan.prepare(self.client, DAY, deadline=ENTRY), result)
        self.assertEqual(result["event_exclusions"], ["SKIP"])
        self.assertEqual({r["symbol"]: r["universe"] for r in result["stocks"]},
                         {"S0": "NIFTY 100", "S1": "NIFTY MIDCAP 150"})
        self.assertCountEqual([call.kwargs["groww_symbol"] for call in self.client.get_historical_candles.call_args_list],
                              ["NSE-S0", "NSE-S1", "NSE-NIFTY100", "NSE-NIFTYMIDCAP150"])

    def test_15_minute_signals_use_prior_matching_volume_and_optional_macd(self):
        reference = prior_sessions(DAY, 20)
        series = {}
        close = 50
        for day in [*reference, DAY]:
            regular = slots(day, pooled_scan.CUTOFF)
            for stamp in slots(day, SESSION_CLOSE) if day != DAY else regular:
                close += 0.1
                volume = (200 if day == DAY else 100) if stamp in regular else 9000
                series[stamp] = Candle(stamp, close - .05, close + .2, close - .2, close, volume)
        daily = {"candles": 200, "last_date": str(reference[-1]), "old_close": close / 1.05,
                 "old_date": "2026-11-06", "last_close": close - 3, **indicator_state([50] * 200)}
        row, gaps = pooled_scan.stock_row("S0", ["NIFTY 50"], "Example", 100, daily,
                                         series, DAY, reference, .01)
        self.assertTrue(row["trend"])
        self.assertEqual(row["relative_volume"], 2)
        self.assertEqual(row["universe"], "NIFTY 100")
        self.assertAlmostEqual(row["momentum"], .05)
        self.assertGreater(row["benchmark_relative_return"], 0)
        self.assertTrue(row["F"])
        self.assertFalse(gaps)
        row, gaps = pooled_scan.stock_row("S0", ["NIFTY MIDCAP 150"], "Example", 100, {},
                                         series, DAY, reference, None)
        self.assertTrue(row["trend"])
        self.assertNotIn("F", row)
        self.assertEqual(set(gaps), {"macd", "index"})
