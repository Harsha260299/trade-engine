"""Exercise the trailing watch with scripted Groww quote failures."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from risk import trailing_stoploss as trailing


class QuoteError(Exception):
    def __init__(self, code, message="Groww rejected the quote"):
        super().__init__(message)
        self.code = code


class TrailingQuoteTests(TestCase):
    def run_watch(self, responses):
        start = datetime(2026, 12, 9, 10, 0, tzinfo=trailing.IST)
        watch = trailing.TrailingWatch()
        elapsed = 6.0
        calls = []
        results = iter(responses)

        def get(timeout):
            nonlocal elapsed
            elapsed += timeout
            if elapsed >= 15:
                watch.stopped.set()
            raise Empty

        def quote(symbol):
            calls.append((symbol, elapsed))
            result = next(results)
            if len(calls) == len(responses):
                watch.stopped.set()
            if isinstance(result, Exception):
                raise result
            return {"bid": result}

        feed = Mock(connected=False)
        feed.events.get.side_effect = get
        feed.events.qsize.return_value = 0
        with (
            TemporaryDirectory() as directory,
            patch.object(trailing, "OUT_DIR", Path(directory)),
            patch.object(trailing, "now", side_effect=lambda: start + timedelta(seconds=elapsed)),
            patch.object(trailing, "time", SimpleNamespace(monotonic=lambda: elapsed)),
            patch.object(trailing, "log") as log,
        ):
            watch._watch(start.date(), feed, [], {"HDFCBANK": 100, "MAXHEALTH": 100}, {}, {}, quote)
            state = json.loads(trailing.result_path(start.date()).read_text(encoding="utf-8"))

        feed.close.assert_called_once()
        return calls, state["contracts"], log

    def test_bad_request_retries_and_recovered_bid_arms_stop(self):
        error = QuoteError("INVALID_REQUEST", "Bad Request. Please check your request parameters")
        calls, contracts, log = self.run_watch([error, 104, 101, 102])

        self.assertEqual([symbol for symbol, _ in calls],
                         ["HDFCBANK", "HDFCBANK", "MAXHEALTH", "HDFCBANK"])
        self.assertEqual(contracts["HDFCBANK"]["exit_bid"], 102)
        self.assertTrue(any("Groww code INVALID_REQUEST" in call.args[0] for call in log.call_args_list))

    def test_second_rejection_gives_next_contract_its_turn(self):
        calls, contracts, _ = self.run_watch([QuoteError(400), QuoteError(400), 101])

        self.assertEqual([symbol for symbol, _ in calls], ["HDFCBANK", "HDFCBANK", "MAXHEALTH"])
        self.assertNotIn("last_bid", contracts["HDFCBANK"])

    def test_rate_limit_pauses_rest_quotes(self):
        calls, _, _ = self.run_watch([QuoteError(429), 101])

        self.assertEqual([symbol for symbol, _ in calls], ["HDFCBANK", "MAXHEALTH"])
        self.assertGreaterEqual(calls[1][1] - calls[0][1], trailing.REST_RATE_LIMIT_PAUSE)
