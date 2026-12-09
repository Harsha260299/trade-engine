"""Exercise intraday momentum selection with a fixed clock and Groww response."""
import csv
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from config.settings import IST
from strategies.momentum import selection
from strategies.momentum.macd_filters import indicator_state


class MomentumSelectionTests(TestCase):
    def test_scan_uses_latest_completed_minute_as_one_provisional_daily_close(self):
        for hour, minute, test in [(12, 30, True), (15, 20, False), (16, 0, True)]:
            with self.subTest(hour=hour, minute=minute, test=test):
                started = datetime(2026, 12, 8, hour, minute, 41, tzinfo=IST)
                cutoff = min(f"{hour:02d}:{minute:02d}", "15:30")
                candle_start = {"12:30": "12:29", "15:20": "15:19", "15:30": "15:29"}[cutoff]
                stock = {"company": "Hindustan Unilever", "universes": ["NIFTY 50"],
                         "last_close": 100.0, "old_close": 100.0, "old_date": "2026-11-06",
                         "lot_size": 300, "candles": 200, **indicator_state([100.0] * 200)}
                prepared = {"date": "2026-12-08", "last_candle": "2026-12-07",
                            "failed": [], "stocks": {"HINDUNILVR": stock}}
                groww = Mock()
                groww.get_historical_candles.return_value = {"candles": [
                    [f"2026-12-08T{cutoff}:00", 120, 140, 120, 140],
                    [f"2026-12-08T{candle_start}:00", 110, 120, 110, 120],
                    ["2026-12-07T15:29:00", 100, 100, 100, 100],
                ]}
                with (
                    TemporaryDirectory() as directory,
                    patch.object(selection, "OUT_DIR", Path(directory)),
                    patch.object(selection, "now", return_value=started),
                    patch.object(selection, "load_prepared", return_value=prepared),
                    patch.object(selection, "prepare_regimes", return_value=None),
                    patch.object(selection.time, "sleep"),
                    patch.object(selection, "log") as log,
                    patch.object(selection, "show_stage"),
                ):
                    selection.select(groww, test=test)
                    prefix = "TEST_" if test else ""
                    with (Path(directory) / f"{prefix}picks_2026-12-08.csv").open(newline="") as file:
                        picks = {row["strategy_id"]: row for row in csv.DictReader(file)}

                call = groww.get_historical_candles.call_args.kwargs
                self.assertEqual(call["end_time"], f"2026-12-08 {cutoff}:00")
                self.assertEqual(call["candle_interval"], groww.CANDLE_INTERVAL_MIN_1)
                result = picks["PF_MACD_05"]
                self.assertEqual(result["price"], "120.0")
                self.assertEqual(result["selection_candle_start_ist"], f"2026-12-08 {candle_start}:00")
                self.assertEqual(result["selection_price_as_of_ist"], call["end_time"])
                self.assertAlmostEqual(float(result["momentum"]), 0.20)
                self.assertAlmostEqual(float(result["ema_12"]), 100 + 20 * (2 / 13))
                messages = [call.args[0] for call in log.call_args_list]
                self.assertIn("loaded completed daily candles through 2026-12-07", messages[0])
                self.assertIn(f"through {cutoff} IST", messages[0])
                self.assertIn("found a same-session candle for 1", messages[1])
                self.assertIn("Ranking 1 stocks using 2026-12-08 intraday closes",
                              next(message for message in messages if message.startswith("Ranking")))
