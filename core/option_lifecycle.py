"""Daily timing and restart state for the momentum and regime portfolios."""
import json
import sys
import time
from datetime import datetime

from config.options import (
    BLOCK_EXPIRY_WINDOW, ENTRY_FROM, ENTRY_HARD_STOP, EXIT_FROM, EXIT_TIME, PREPARE_BEFORE_EXIT,
    PREPARE_FROM, PREPARE_UNTIL,
)
from core.scheduler import check_stop, clock, request_stop, stopped, wait_or_stop
from execution import pooled_option_execution as pooled
from execution.option_execution import (
    due_rows, entry, exit_trades, open_rows, publish_trailing_results, show_open_trades, start_trailing,
)
from market_data.market_calendar import expiry_window_clear, is_session as trading_day
from risk import trailing_stoploss as trailing
from storage.google_sheets import sync
from storage.session_journal import write_json
from storage.trade_repository import read_log
from strategies.momentum import pooled_scan, selection as sel


def status_file(today):
    return sel.OUT_DIR / f"status_{today}.json"


def status(today):
    path = status_file(today)
    return json.loads(path.read_text()) if path.exists() else {}


def set_status(today, **values):
    write_json(status_file(today), {**status(today), **values})


def prepared(today):
    """True when today's preparation finished without failed stocks."""
    return sel.preparation_ready(sel.load_prepared(), today)


def warm_regimes(groww, today):
    deadline = datetime.fromisoformat(f"{today}T{sel.REGIME_WARM_DEADLINE}").replace(tzinfo=sel.IST)
    return sel.prepare_regimes(groww, today, check_stop, deadline=deadline)


class Memo:
    """Things the automatic mode remembers while it runs."""

    def __init__(self):
        self.said = set()
        self.activity = None
        self.sync_due = True       # sync once at start-up
        self.last_sync = 0.0
        self.prepare_tries = {}
        self.last_prepare = 0.0
        self.history_report_day = None
        self.regime_scan_day = None
        self.pooled_scan_day = None
        self.next_exit_check = 0.0
        self.trailing = trailing.TrailingWatch()
        self.trailing_resume_day = None
        self.finishing_morning_exit = False
        self.open_inventory_day = None

    def say(self, message):
        if message not in self.said:  # log each waiting message once
            self.said.add(message)
            sel.log(message)


def step(groww, memo):
    """Do the next due task, if any. Called every 20 seconds."""
    today, now_ = sel.now().date(), clock()
    scheduled = trading_day(today)
    rows = read_log()
    if publish_trailing_results(today, rows):
        memo.sync_due = True
    due = due_rows(rows, today) if scheduled else []
    pending = bool(due)
    if memo.open_inventory_day != today:
        show_open_trades(today, open_rows(rows) if memo.open_inventory_day is None else due)
        memo.open_inventory_day = today

    # 1) Exit open trades (and record any missed exits).
    if pending and now_ >= EXIT_FROM and time.monotonic() >= memo.next_exit_check:
        sel.log("starting exit")
        memo.activity = "Watching scheduled exits"
        memo.finishing_morning_exit = True
        try:
            result = exit_trades(groww, memo.trailing)
        finally:
            memo.finishing_morning_exit = False
            if memo.trailing.manual_quit_at is not None:
                request_stop()
        check_stop()
        memo.sync_due = True
        if result is not False:
            memo.last_sync = 0.0
            return
        now_ = clock()
        delay = 30 if now_ < EXIT_TIME else 300
        memo.next_exit_check = time.monotonic() + delay

    if scheduled and not pending and trailing.START <= now_ < trailing.END and \
            memo.trailing_resume_day != today:
        memo.trailing_resume_day = today
        start_trailing(groww, today, memo.trailing, rows)

    # 2) Upload the saved exit and comparison results together, retrying failures every 15 minutes.
    if memo.sync_due and not memo.trailing.active and time.time() - memo.last_sync > 900:
        memo.last_sync = time.time()
        try:
            sync()
            memo.sync_due = False
        except Exception as error:
            sel.log(f"sheet sync failed, will retry: {error!r}")

    if not scheduled:
        memo.say(f"{today}: scheduled NSE closure")
        return
    if pending and PREPARE_BEFORE_EXIT <= now_ < EXIT_TIME:
        memo.say(f"{today}: open trades; exit monitor takes priority")
        return

    # 3) Prepare history and indicators (up to 3 tries, 10 minutes apart).
    history_ready = prepared(today)
    tries = memo.prepare_tries.get(today, 0)
    done = status(today).get("entry")
    if (not done and sel.REGIME_SCAN_FROM <= now_ < ENTRY_FROM and memo.pooled_scan_day != today
            and (not BLOCK_EXPIRY_WINDOW or expiry_window_clear(today)[0])):
        memo.pooled_scan_day = today
        memo.activity = "Collecting Pooled Top 5 cutoff data"
        deadline = datetime.fromisoformat(f"{today}T{sel.REGIME_WARM_DEADLINE}").replace(tzinfo=sel.IST)
        try:
            pooled_scan.prepare(groww, today, deadline=deadline)
        except (Exception, SystemExit) as error:
            sel.log(f"Pooled Top 5 warm-up unavailable: {error}")
    if not history_ready and PREPARE_FROM <= now_ < PREPARE_UNTIL \
            and tries < 3 and time.time() - memo.last_prepare > 600:
        memo.prepare_tries[today] = tries + 1
        memo.last_prepare = time.time()
        sel.log(f"Caching completed daily history for afternoon selection (try {tries + 1} of 3)")
        sel.prepare(groww, stop_check=check_stop)
        return

    if not done and history_ready and memo.history_report_day != today:
        history = sel.load_prepared() or {}
        last_candle = history.get("last_candle")
        through = f" through {last_candle}" if last_candle else ""
        memo.say(f"{today}: prepared.json has completed daily candles{through}. "
                 f"Today's ({today}) one-minute candles will be fetched during stock selection at 15:20 IST.")
        memo.history_report_day = today
    if (not done and sel.REGIME_SCAN_FROM <= now_ < ENTRY_FROM
            and memo.regime_scan_day != today and history_ready):
        memo.regime_scan_day = today
        if ((not BLOCK_EXPIRY_WINDOW or expiry_window_clear(today)[0])
                and not sel.regime_snapshot_path(today).exists()):
            memo.activity = "Collecting regime data"
            warm_regimes(groww, today)
            return

    # 4) Entry: selection at 3:20, quotes at 3:25.
    if not done and now_ >= ENTRY_FROM:
        if now_ > ENTRY_HARD_STOP:
            if not pooled.session_path(today).exists():
                pooled.record_session(today, pooled.empty_session(today, "Missed", "Entry window expired"))
            set_status(today, entry="missed: started after 3:29:45 PM")
            sel.log("entry missed today: started too late")
        elif not history_ready:
            memo.activity = "Collecting Pooled Top 5 entry depth"
            entry(groww, run_legacy=False)
            memo.sync_due = True
            set_status(today, entry="legacy preparation incomplete; Pooled Top 5 evaluated")
        else:
            sel.log("starting entry")
            memo.activity = "Selecting stocks and collecting entry quotes"
            try:
                entry(groww)
                result = "done"
            except SystemExit as stop:  # deliberate stop, e.g. no picks
                result = f"stopped: {stop}"
                sel.log(f"Entry {result}")
            set_status(today, entry=result)
            memo.sync_due = True
        return
    if not done:
        memo.say(f"{today}: waiting for {ENTRY_FROM} IST entry setup")
    else:
        memo.say(f"{today}: entry {done}; waiting for the next exit")


def listen_for_quit(memo):
    """Read a quit command without blocking shutdown on console input."""
    import msvcrt

    command = []
    try:
        while not stopped():
            if not msvcrt.kbhit():
                time.sleep(0.1)
                continue
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()  # discard the rest of a special key
            elif key in ("\r", "\n"):
                print(flush=True)
                if "".join(command).strip().lower() == "quit":
                    close_comparisons = memo.trailing.request_manual_quit(sel.now())
                    if not close_comparisons or not memo.finishing_morning_exit:
                        request_stop()
                    return
                command.clear()
            elif key == "\b":
                if command:
                    command.pop()
                    print("\b \b", end="", flush=True)
            elif key.isprintable():
                command.append(key)
                print(key, end="", flush=True)
    except OSError:
        return  # Ctrl+C still works if the console stops accepting input.


def manual_exit(groww):
    """Run the same morning exit and trailing comparison from the CLI."""
    from core.lifecycle_manager import option_lock

    with option_lock():
        comparison = trailing.TrailingWatch()
        try:
            exit_trades(groww, comparison)
            while comparison.active:
                wait_or_stop(0.25)
            publish_trailing_results(sel.now().date(), read_log())
        finally:
            comparison.close()
