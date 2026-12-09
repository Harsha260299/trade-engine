"""Verify that drop-in strategies reach paper fills and exit routing."""
import csv
import json
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from config.settings import IST
from core.strategy_registry import discover_options
from execution import option_execution as execution
from market_data import clock
from reporting import daily_report, strategy_events
from storage import trade_repository as repository
from strategies import options
from strategies.momentum import selection
from strategies.momentum.macd_filters import indicator_state


class OptionStrategyTests(TestCase):
    def test_drop_in_strategy_flows_through_selection_and_entry(self):
        started = datetime(2026, 12, 8, 15, 20, tzinfo=IST)
        stock = {"company": "Example", "universes": ["NIFTY 50"],
                 "last_close": 100, "old_close": 100, "old_date": "2026-11-06",
                 "lot_size": 300, "candles": 200, **indicator_state([100] * 200)}
        prepared = {"date": str(started.date()), "stocks": {"EXAMPLE": stock}, "failed": []}
        quote = {"last_price": 112, "depth": {"sell": [{"price": 10, "quantity": 300}]}}
        contract = {"lot": 300, "ce": "EXAMPLE-CE", "pe": "EXAMPLE-PE", "strike": 110,
                    "expiry": "2026-12-29", "futures": []}
        groww = Mock()
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "test_drop_in.py").write_text(
                "from strategies.option_strategy import OptionStrategy\n"
                "from strategies.trailing_stop_loss import with_trailing_stop_loss\n"
                "def select(rows):\n"
                "    return [{**rows[0], 'strategy_details': {'reason': 'test selector'}}]\n"
                "STRATEGIES = (with_trailing_stop_loss(OptionStrategy('DROP_IN', 'Drop In', select)),)\n",
                encoding="utf-8",
            )
            self.addCleanup(sys.modules.pop, "strategies.options.test_drop_in", None)
            with patch.object(options, "__path__", [*options.__path__, directory]):
                strategies = discover_options()
            self.assertIn("DROP_IN", [strategy.strategy_id for strategy in strategies])

            with (
                patch.object(selection, "OPTION_RULES", strategies),
                patch.object(selection, "OUT_DIR", path),
                patch.object(selection, "now", return_value=started),
                patch.object(selection, "is_session", return_value=True),
                patch.object(selection, "load_prepared", return_value=prepared),
                patch.object(selection, "cutoff_prices",
                             return_value={"EXAMPLE": (112, started.replace(minute=19))}),
                patch.object(selection, "prepare_regimes", return_value=None),
                patch.object(selection, "log"),
                patch.object(clock, "OUT_DIR", path),
                patch.object(strategy_events, "print_status"),
                patch.object(repository, "LOG_FILE", path / "trade_log.csv"),
                patch.object(daily_report, "STATE", path),
                patch.object(daily_report, "OUTPUT", path),
            ):
                selection.select(groww, test=False)
                with (path / f"picks_{started.date()}.csv").open(newline="", encoding="utf-8") as file:
                    picks = {row["strategy_id"]: row for row in csv.DictReader(file)}
                self.assertEqual(picks["PF"]["stop_loss"], "Yes")
                self.assertEqual(picks["PF_NSL"]["stop_loss"], "No")
                self.assertEqual(picks["P5"]["trailing_stop_loss"], "Yes")
                pick = picks["DROP_IN"]
                self.assertEqual((pick["stop_loss"], pick["trailing_stop_loss"]), ("No", "Yes"))

                with ExitStack() as entry_patches:
                    for mock in (
                        patch.object(selection, "instruments"),
                        patch.object(execution, "trading_day", return_value=True),
                        patch.object(execution.pooled, "entry_plan", return_value={"fills": []}),
                        patch.object(execution, "expiry_window_clear", return_value=(True, None)),
                        patch.object(execution, "clock", return_value="15:25:00"),
                        patch.object(execution, "wait_until"),
                        patch.object(execution, "session_future"),
                        patch.object(execution, "session_confirmed", return_value=True),
                        patch.object(execution, "contracts", return_value=contract),
                        patch.object(execution, "quote", return_value=quote),
                    ):
                        entry_patches.enter_context(mock)
                    execution.entry(groww)
                fills = {row["Strategy ID"]: row for row in repository.read_log()}
                recorded = fills["DROP_IN"]
                self.assertEqual(recorded[repository.TRAILING_STOP_APPLIED], "Yes")
                self.assertEqual(recorded["Stop-loss applied"], "No")
                self.assertEqual(json.loads(recorded["Strategy details"]), {"reason": "test selector"})
                result = daily_report.build_report()["options"]["by_strategy"]["DROP_IN"]
                self.assertEqual(result["status_counts"], {"OPEN": 1})
                self.assertIn("DROP_IN | Drop In", (path / "run.log").read_text(encoding="utf-8"))

    def test_trailing_watch_uses_saved_opt_in_and_accepts_legacy_rows(self):
        day = datetime(2026, 12, 9, tzinfo=IST).date()
        common = {"Exit date": str(day), "ATM CE exit reason": "Time exit 10:00 AM",
                  "ATM CE entry premium (3:25 PM)": "10", "ATM CE trading symbol": "EXAMPLE-CE"}
        rows = [
            {**common, "Trade key": "included", repository.TRAILING_STOP_APPLIED: "Yes"},
            {**common, "Trade key": "skipped", repository.TRAILING_STOP_APPLIED: "No"},
            {**common, "Trade key": "older"},
        ]
        comparison = Mock(active=False)
        with patch.object(execution, "clock", return_value="10:01:00"):
            execution.start_trailing(Mock(), day, comparison, rows)
        self.assertEqual(comparison.start.call_args.args[4],
                         {"included": "EXAMPLE-CE", "older": "EXAMPLE-CE"})
