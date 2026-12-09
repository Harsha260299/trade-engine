"""Independent ATM call paper exit comparison using observed best bids."""
import json
import math
import os
import time
from collections import deque
from datetime import datetime, timedelta
from queue import Empty
from threading import Event, Thread

from config.settings import OUT_DIR, IST
from market_data.clock import log, now
from market_data.option_feed import depth_book


START = "10:00:00"
END = "11:00:00"
MIN_GAIN = 0.03
TRAIL = 0.01
MAX_FINAL_BID_AGE = timedelta(seconds=5)
DEPTH_SILENCE = timedelta(seconds=5)
REST_INTERVAL = 0.4
REST_RATE_LIMIT_PAUSE = 5
STATUS_INTERVAL = 30
COLUMN = "10–11 AM ATM CE trailing stop net return %"


def result_path(today):
    return OUT_DIR / f"trailing_exit_{today}.json"


class TrailingWatch:
    """Continue consuming the morning feed without delaying its exit records."""

    def __init__(self):
        self.feed = None
        self.worker = None
        self.stopped = Event()
        self.manual_quit_at = None

    def start(self, today, feed, buffered, entries, trade_keys, *, make_feed, rest_bid):
        path = result_path(today)
        if not entries or self.active:
            return
        end = datetime.fromisoformat(f"{today}T{END}").replace(tzinfo=IST)
        if now() >= end:
            return
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if saved.get("status") == "finished":
            return
        self.stopped.clear()
        self.feed = feed if feed is not None else make_feed()
        self.worker = Thread(target=self._watch,
                             args=(today, self.feed, buffered, entries, trade_keys, saved, rest_bid),
                             daemon=True)
        self.worker.start()

    @property
    def active(self):
        return self.worker is not None and self.worker.is_alive()

    def close(self):
        self.stopped.set()
        if self.worker is not None:
            self.worker.join()

    def request_manual_quit(self, stamp):
        """Fix the paper exit time when the user actually enters quit."""
        if START <= stamp.strftime("%H:%M:%S") < END:
            self.manual_quit_at = stamp
            return True
        return False

    def _watch(self, today, feed, buffered, entries, trade_keys, saved, rest_bid):
        start = datetime.fromisoformat(f"{today}T{START}").replace(tzinfo=IST)
        end = datetime.fromisoformat(f"{today}T{END}").replace(tzinfo=IST)
        path = result_path(today)
        started = now()
        contracts = saved.get("contracts", {})
        for symbol, entry in entries.items():
            contracts.setdefault(symbol, {"entry": entry})
        state = {"date": str(today), "minimum_gain": MIN_GAIN, "trail": TRAIL,
                 "status": "watching", "trade_keys": {**saved.get("trade_keys", {}), **trade_keys},
                 "contracts": contracts, "watch_starts": saved.get("watch_starts", [])}
        state["watch_starts"].append(started.isoformat())
        last_book = {symbol: (datetime.fromisoformat(contract["last_bid_at"]),
                              contract["last_bid"], contract["last_bid_source"])
                     for symbol, contract in contracts.items() if "last_bid_at" in contract}
        pending = {symbol for symbol, contract in contracts.items() if "exit_bid" not in contract}
        for symbol in pending:
            contracts[symbol].pop("reason", None)
        rest_targets = deque(sorted(pending))
        last_depth = {}
        rest_calls = 0
        retry_symbol = None

        def current_cutoff():
            quit_at = self.manual_quit_at
            return quit_at if quit_at is not None and start <= quit_at < end else end

        def save():
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(state, indent=1), encoding="utf-8")
            os.replace(temp, path)

        def record_exit(symbol, stamp, bid, reason):
            contracts[symbol].update(exit_bid=bid, exit_at=stamp.isoformat(), reason=reason)
            pending.remove(symbol)

        def observe(event, source="stream"):
            symbol, stamp, kind, value = event
            cutoff = current_cutoff()
            if symbol not in pending or kind != "depth" or not start <= stamp <= cutoff:
                return
            if symbol in last_book and stamp < last_book[symbol][0]:
                return
            if source == "stream":
                if not timedelta(0) <= min(now(), cutoff) - stamp <= DEPTH_SILENCE:
                    return
                value = depth_book(value)
            bid = value.get("bid")
            if not bid or not math.isfinite(bid) or bid <= 0:
                bid = None
            contract = contracts[symbol]
            last_book[symbol] = (stamp, bid, source)
            contract.update(last_bid_at=stamp.isoformat(), last_bid=bid, last_bid_source=source)
            if source == "stream":
                last_depth[symbol] = stamp
            if bid is None or stamp == cutoff:
                return
            peak = contract.get("peak")
            if peak is None:
                if bid + 1e-9 >= contract["entry"] * (1 + MIN_GAIN):
                    contract.update(peak=bid, activated_at=stamp.isoformat())
            elif bid > peak:
                contract["peak"] = bid
            elif bid <= peak * (1 - TRAIL) + 1e-9:
                contract["trigger_level"] = round(peak * (1 - TRAIL), 6)
                record_exit(symbol, stamp, bid, "1% trailing stop")
                contract["exit_bid_source"] = source
                save()
                log(f"Trailing stop hit: {symbol}, bid {bid:.2f}, peak {peak:.2f} ({source})")

        def drain():
            for _ in range(feed.events.qsize()):
                try:
                    observe(feed.events.get_nowait())
                except Empty:
                    break

        def report():
            armed = sum("peak" in contracts[symbol] for symbol in pending)
            stamp = now()
            fresh = sum(symbol in last_book and last_book[symbol][1] is not None and
                        timedelta(0) <= stamp - last_book[symbol][0] <= MAX_FINAL_BID_AGE
                        for symbol in pending)
            stopped = sum(c.get("reason") == "1% trailing stop" for c in contracts.values())
            log(f"Trailing watch: {len(pending)} open calls, {armed} armed with no stop hit, "
                    f"{len(pending) - armed} waiting for +3%, {stopped} trailing stops hit; "
                    f"{fresh} open calls with a fresh bid, "
                    f"depth {'connected' if feed.connected else 'unavailable'}, {rest_calls} REST checks",
                    terminal=False)

        try:
            save()
            log(f"10–11 AM trailing comparison {'resumed' if saved else 'started'} for "
                    f"{len(pending)} open call contracts at {started:%H:%M:%S} IST")
            if started > start + DEPTH_SILENCE and not buffered:
                log("Trailing coverage starts with observed bids after launch; earlier bids unavailable")
            for event in buffered:
                observe(event)
            next_status = next_rest = time.monotonic()
            while (pending and now() < current_cutoff()
                   and not self.stopped.is_set()):
                try:
                    observe(feed.events.get(timeout=0.25))
                except Empty:
                    pass
                tick = time.monotonic()
                if tick >= next_rest:
                    rest_delay = REST_INTERVAL
                    drain()
                    stamp = now()
                    if start <= stamp < current_cutoff() and not self.stopped.is_set():
                        for _ in range(len(rest_targets)):
                            symbol = rest_targets[0]
                            rest_targets.rotate(-1)
                            if symbol in pending and (not feed.connected or
                                    stamp - last_depth.get(symbol, started) >= DEPTH_SILENCE):
                                is_retry = symbol == retry_symbol
                                retry_symbol = None
                                try:
                                    response = rest_bid(symbol)
                                except Exception as error:
                                    error_type = type(error).__name__
                                    code = str(getattr(error, "code", "") or "unavailable")
                                    message = str(error)
                                    normalized = message.lower()
                                    log(f"Trailing quote NSE/FNO {symbol} failed "
                                        f"({error_type}, Groww code {code}): {message}")
                                    if code == "429" or "rate limit" in normalized:
                                        rest_delay = REST_RATE_LIMIT_PAUSE
                                    elif not is_retry and (code == "400" or normalized.startswith("bad request")):
                                        # Retry in the next REST slot, after checking the feed and cutoff.
                                        retry_symbol = symbol
                                        rest_targets.rotate(1)
                                    break
                                stamp = now()
                                drain()
                                if response is not None:
                                    rest_calls += 1
                                    if stamp - last_depth.get(symbol, start) >= DEPTH_SILENCE:
                                        observe((symbol, stamp, "depth", response), "REST fallback")
                                break
                    next_rest = time.monotonic() + rest_delay
                if tick >= next_status:
                    save()
                    report()
                    next_status = time.monotonic() + STATUS_INTERVAL
            drain()
            cutoff = current_cutoff()
            manual_quit = cutoff < end
            cutoff_reached = now() >= cutoff
            manual_fills = 0
            manual_unavailable = 0
            for symbol in sorted(pending):
                stamp, bid, source = last_book.get(symbol, (start, None, None))
                if cutoff_reached and bid and timedelta(0) <= cutoff - stamp <= MAX_FINAL_BID_AGE:
                    record_exit(symbol, cutoff, bid, "Manual quit" if manual_quit else "11:00 AM hard stop")
                    contracts[symbol].update(bid_at=stamp.isoformat(), exit_bid_source=source)
                    manual_fills += manual_quit
                elif manual_quit:
                    contracts[symbol].update(reason="Manual quit (no fresh bid)",
                                             exit_at=cutoff.isoformat())
                    manual_unavailable += 1
                else:
                    contracts[symbol]["reason"] = (
                        "No fresh bid at 11:00 AM" if cutoff_reached else "Watch interrupted")
            state["status"] = "finished" if cutoff_reached or not pending else "incomplete"
            save()
            if manual_quit:
                log(f"Manual quit: {manual_fills} comparison exits, "
                        f"{manual_unavailable} without a fresh bid")
            filled = sum("exit_bid" in contract for contract in contracts.values())
            log(f"10–11 AM trailing comparison recorded {filled}/{len(contracts)} option exits")
        except Exception as error:
            log(f"Trailing comparison failed ({type(error).__name__})")
        finally:
            feed.close()
