"""Offline checks for status snapshots and the preparation readiness gate."""
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from config.settings import IST
from core.minute_status import MinuteStatus
from execution import option_execution
from reporting import minute_status as reporting
from storage.google_sheets import StatusSheet
from strategies.momentum import selection


class MinuteStatusTests(TestCase):
    def test_options_minute_snapshots_still_sync_without_printing_dashboard(self):
        stamp = datetime(2026, 12, 8, 9, 28, tzinfo=IST)
        status = reporting.PortfolioStatus("options", "2026-12-07", "Watching scheduled exits")
        with patch("core.minute_status.sheet_id", return_value=None):
            minute = MinuteStatus(("options",))
        minute.sheet = Mock()
        with (
            patch("core.minute_status.now", return_value=stamp),
            patch("core.minute_status.collect", return_value=[status]),
            patch("core.minute_status.show") as show,
        ):
            minute.tick()
            minute.sync_tick()
        show.assert_not_called()
        minute.sheet.update.assert_called_once_with(stamp, status)

    def test_option_terminal_groups_contracts_and_reports_missing_exits(self):
        day = date(2026, 12, 8)
        row = {"Exit date": str(day), "ATM CE trading symbol": "AAA-CE",
               "ATM CE entry premium (3:25 PM)": "4.25", "ATM PE trading symbol": "AAA-PE",
               "ATM PE buy premium (3:25 PM)": "3.00"}
        with patch.object(option_execution, "print_status") as output:
            option_execution.show_open_trades(day, [row, row])
            opening = output.call_args.args[0]
            row.update({"ATM CE exit premium (10:00 AM)": "5.00",
                        "ATM CE exit reason": "Time exit 10:00 AM"})
            option_execution.show_exits(day, [row, row], updated=True)
            settlement = output.call_args.args[0]
            row["ATM PE sell premium (exit)"] = "2.80"
            option_execution.show_exits(day, [row, row], updated=True)
        self.assertEqual(opening.count("AAA-CE"), 1)
        self.assertIn("2 paper positions", opening)
        self.assertEqual(settlement.count("AAA-CE"), 1)
        self.assertIn("AAA-PE | Exit unavailable", settlement)
        self.assertIn("trade_log.csv updated", settlement)
        self.assertNotIn("All scheduled paper trades closed", settlement)
        self.assertIn("All scheduled paper trades closed (4 contract positions)", output.call_args.args[0])

    def test_pending_picks_have_no_capital_and_fills_use_the_contract_lot(self):
        day = date(2026, 12, 4)
        with TemporaryDirectory() as directory, patch.object(selection, "OUT_DIR", Path(directory)):
            (selection.OUT_DIR / f"picks_{day}.csv").write_text(
                "strategy_id,strategy,symbol,lot_size\nPF,Priority Fill,AAA,10\nPF,Priority Fill,BBB,20\n",
                encoding="utf-8",
            )
            with patch.object(reporting, "read_log", return_value=[]):
                pending = reporting.options_status(day, None)
            self.assertEqual(pending.capital, 0)
            self.assertEqual(pending.strategies["PF"].positions["AAA"].state, "Selected")
            row = {"Entry date": str(day), "Strategy ID": "PF", "NSE trade code": "AAA", "Lot size": "12",
                   "ATM CE entry premium (3:25 PM)": "4.25", "ATM CE exit premium (10:00 AM)": "5.00"}
            with patch.object(reporting, "read_log", return_value=[row]):
                filled = reporting.options_status(day, None)
        strategy = filled.strategies["PF"]
        self.assertEqual(strategy.description, "1/2 filled")
        self.assertEqual(strategy.positions["BBB"].state, "No fill")
        self.assertEqual(filled.capital, 51)
        self.assertIn("AAA [Closed, INR 51.00/lot (1 × 12 units)]", strategy.details(options=True))

    def test_preparation_checkpoints_are_ineligible_until_complete(self):
        stamp = datetime(2026, 12, 4, 8, tzinfo=IST)
        day = stamp.date()
        members = {"AAA": ["NIFTY 50"], "BBB": ["NIFTY 50"]}
        daily = {day - timedelta(days=31): [0, 0, 100], day - timedelta(days=1): [0, 0, 101]}
        counter = Mock(side_effect=[0, 0, 11, 11, 11])

        def fetch(_, symbol, _day):
            cache = selection.load_prepared()
            self.assertFalse(selection.preparation_ready(cache, day))
            if symbol == "BBB":
                self.assertEqual(cache["preparation"]["processed"], 1)
                self.assertIn("AAA", cache["stocks"])
            return daily

        with (
            TemporaryDirectory() as directory,
            patch.object(selection, "OUT_DIR", Path(directory)),
            patch.object(selection, "now", return_value=stamp),
            patch.object(selection, "load_universe", return_value=members),
            patch.object(selection, "instruments"),
            patch.object(selection, "lot_sizes", return_value={"AAA": 10, "BBB": 20}),
            patch.object(selection, "company_names", return_value={}),
            patch.object(selection, "daily_candles", side_effect=fetch),
            patch.object(selection.time, "monotonic", counter),
            patch.object(selection, "log"),
        ):
            selection.prepare(object())
            cache = selection.load_prepared()
        self.assertTrue(selection.preparation_ready(cache, day))
        self.assertEqual(cache["preparation"]["status"], "COMPLETE")
        self.assertEqual(cache["preparation"]["processed"], 2)
        self.assertTrue(selection.preparation_ready({"date": str(day), "failed": []}, day))

    def test_sheet_updates_one_status_tab_and_clears_stale_rows(self):
        tab = Mock(row_count=100, col_count=8)
        sheet = Mock()
        sheet.worksheet.return_value = tab
        stamp = datetime(2026, 12, 4, 15, 25, tzinfo=IST)
        status = reporting.PortfolioStatus("options", str(stamp.date()), "Selections saved")
        tab.get.return_value = [["old"]] * (len(status.sheet_rows(stamp)) + 1)
        status.position("PF", "Priority Fill", "AAA", 100, "Open", 2.5)
        with patch("storage.google_sheets.open_sheet", return_value=sheet):
            StatusSheet("sheet-test").update(stamp, status)
        sheet.worksheet.assert_called_once_with("Minute Status")
        values = tab.update.call_args.kwargs["values"]
        self.assertEqual(values[4][:7], ["PF", "Priority Fill", "1/1 filled", "AAA", 1, "", 250])
        self.assertEqual(values[-1], [""] * 8)
        self.assertTrue(tab.update.call_args.kwargs["raw"])

    def test_sync_skips_unavailable_data_and_deduplicates_the_minute(self):
        stamp = datetime(2026, 12, 4, 15, 25, tzinfo=IST)
        good = reporting.PortfolioStatus("options", str(stamp.date()), "Entry done")
        unavailable = reporting.PortfolioStatus("cash-equity", "", "Status unavailable", available=False)
        with patch("core.minute_status.sheet_id", return_value=None):
            minute = MinuteStatus(("options", "cash-equity"))
        minute.sheet = Mock()
        minute.latest = stamp, [good, unavailable]
        minute.sync_tick()
        minute.sync_tick()
        minute.sheet.update.assert_called_once_with(stamp, good)
        self.assertIn("cash-equity: local status unavailable", minute.sheet_message)
