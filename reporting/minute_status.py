"""Build the terminal and Sheets summaries from saved paper selections and fills."""
import csv
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass, field

from config.cash_equity import OUTPUT
from config.closing_strength import STATE
from core.strategy_registry import OPTION_STRATEGIES, PORTFOLIOS
from execution.charges import round_half_up
from execution.pooled_option_execution import UNFILLED, session_path
from market_data.clock import print_status
from market_data.market_calendar import is_session
from storage.session_journal import read_json
from storage.trade_repository import read_log
from strategies.momentum import selection


@dataclass
class Position:
    size: int | None
    state: str
    entry_price: float | None = None
    lots: int = 1

    @property
    def capital(self):
        if self.size and self.entry_price:
            return round_half_up(self.entry_price * self.size * self.lots)
        return 0.0

    def describe(self, symbol, *, options):
        if self.capital:
            per_lot = "/lot" if self.lots == 1 else ""
            sizing = (f"INR {self.capital:,.2f}{per_lot} ({self.lots} × {self.size} units)" if options
                      else f"{self.size} shares × INR {self.entry_price:,.2f} = INR {self.capital:,.2f}")
        elif options and self.size:
            sizing = f"lot size {self.size}"
        else:
            return f"{symbol} [{self.state}]"
        return f"{symbol} [{self.state}, {sizing}]"


@dataclass
class StrategyStatus:
    name: str
    positions: dict[str, Position] = field(default_factory=dict)
    session_result: str = ""

    @property
    def capital(self):
        return round_half_up(sum(position.capital for position in self.positions.values()))

    @property
    def filled(self):
        return sum(position.entry_price is not None for position in self.positions.values())

    @property
    def description(self):
        if self.session_result:
            return self.session_result
        if not self.positions:
            return "No recorded picks"
        if self.filled:
            return f"{self.filled}/{len(self.positions)} filled"
        return ", ".join(dict.fromkeys(position.state for position in self.positions.values()))

    def details(self, *, options):
        return " · ".join(position.describe(symbol, options=options) for symbol, position in self.positions.items())


@dataclass
class PortfolioStatus:
    group: str
    session: str
    activity: str
    available: bool = True
    strategies: dict[str, StrategyStatus] = field(init=False)

    def __post_init__(self):
        self.strategies = {key: StrategyStatus(OPTION_STRATEGIES.get(key, key))
                           for key in PORTFOLIOS[self.group].strategies}

    def position(self, key, name, symbol, size, state, price=None, *, lots=1):
        if key not in self.strategies:
            self.strategies[key] = StrategyStatus(name)
        self.strategies[key].positions[symbol] = Position(
            int(size) if size else None, state, float(price) if price else None, lots)

    @property
    def capital(self):
        return round_half_up(sum(strategy.capital for strategy in self.strategies.values()))

    def sheet_rows(self, stamp):
        rows = [
            ["Updated (IST)", "Portfolio", "Entry session", "Activity", "Paper capital across variants (INR)"],
            [stamp.strftime("%Y-%m-%d %H:%M:%S"), PORTFOLIOS[self.group].name,
             self.session, self.activity, self.capital],
            [],
            ["Strategy ID", "Strategy", "Paper fills", "Selected symbols", "Filled lots", "Filled shares",
             "Paper capital (INR)", "Per-symbol amount and size (INR)"],
        ]
        options = self.group != "cash-equity"
        for key, strategy in self.strategies.items():
            shares = sum(position.size or 0 for position in strategy.positions.values() if position.entry_price)
            lots = sum(position.lots for position in strategy.positions.values() if position.entry_price)
            rows.append([key, strategy.name, strategy.description, ", ".join(strategy.positions),
                         lots if options else "", "" if options else shares, strategy.capital,
                         strategy.details(options=options)])
        return rows


def latest_file_date(directory, prefix, suffix, today):
    return max((day for file in directory.glob(f"{prefix}????-??-??{suffix}")
                if (day := file.stem.removeprefix(prefix)) <= today), default="")


def options_status(day, activity):
    today = str(day)
    directory = selection.OUT_DIR
    entry = (read_json(directory / f"status_{today}.json") or {}).get("entry")
    data = selection.load_prepared()
    progress = ""
    if data and data["date"] == today:
        prep = data.get("preparation", {})
        ready, failed = len(data["stocks"]), len(data["failed"])
        rejected = len(data.get("rejected", {}))
        state = prep.get("status", "INCOMPLETE" if failed else "COMPLETE")
        counts = f"{ready} ready, {rejected} rejected, {failed} failed"
        if prep:
            counts = f"{prep['processed']}/{prep['total']} checked, {counts}"
        if state == "COLLECTING":
            progress = f"Collecting data ({counts})"
        else:
            progress = f"Data collection {state.lower()} ({counts})"

    rows = [row for row in read_log() if row.get("Entry date") and row["Entry date"] <= today]
    session = max(latest_file_date(directory, "picks_", ".csv", today),
                  latest_file_date(directory, "pooled_session_", ".json", today),
                  max((row["Entry date"] for row in rows), default=""), today if entry else "")
    if not activity:
        if not is_session(day):
            activity = "Scheduled NSE closure"
        elif entry:
            activity = f"Entry {entry}"
        elif session == today:
            activity = "Selections saved"
        elif not progress:
            activity = "Waiting for data collection"
    status = PortfolioStatus("options", session, " | ".join(filter(None, (activity, progress))))
    if not session:
        return status
    pooled = read_json(session_path(session, directory)) or {}
    for key, outcome in pooled.get("strategies", {}).items():
        if key in status.strategies:
            status.strategies[key].session_result = (
                f"{outcome['status']} | {outcome['candidate_count']} candidates, {outcome['pick_count']} picks")

    fills = [row for row in rows if row["Entry date"] == session and row.get("ATM CE entry premium (3:25 PM)")]
    finished = fills or session != today or entry
    path = directory / f"picks_{session}.csv"
    names = {name: key for key, name in OPTION_STRATEGIES.items()}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                name = row.get("strategy", "")
                key = row.get("strategy_id") or names.get(name, name)
                status.position(key, name, row["symbol"], row.get("lot_size"),
                                "No fill" if finished else "Selected")
    for row in fills:
        name = row.get("Strategy", "")
        key = row.get("Strategy ID") or names.get(name, name)
        state = "Open"
        if row.get("ATM CE exit premium (10:00 AM)"):
            state = "Closed"
        elif row.get("ATM CE exit reason"):
            state = UNFILLED if row["ATM CE exit reason"] == UNFILLED else "Exit unavailable"
        status.position(key, name, row["NSE trade code"], row.get("Lot size"),
                        state, row["ATM CE entry premium (3:25 PM)"], lots=int(row.get("Planned lots") or 1))
    return status


def closing_status(day, _):
    path = STATE / "paper.sqlite"
    status = PortfolioStatus("closing-strength", "", "Waiting for a session update")
    if not path.is_file():
        return status
    today = str(day)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        run = db.execute("SELECT day, status, detail FROM runs WHERE day<=? ORDER BY day DESC LIMIT 1",
                         (today,)).fetchone()
        last_entry = db.execute("SELECT max(entry_date) FROM trades WHERE entry_date<=?", (today,)).fetchone()[0]
        status.session = max(run[0] if run else "", last_entry or "")
        if run and run[0] == today:
            status.activity = f"{run[1].title()} ({run[2]})"
        if not status.session:
            return status
        chosen = db.execute("SELECT symbol, payload FROM audit WHERE day=? AND stage='SELECTED' ORDER BY id",
                            (status.session,)).fetchall()
        if not chosen and run and run[:2] == (status.session, "COMPLETE"):
            # Recover selected stocks from older audits that predate the SELECTED stage.
            market = db.execute("SELECT payload FROM audit WHERE day=? AND stage='MARKET' ORDER BY id DESC LIMIT 1",
                                (status.session,)).fetchone()
            if market:
                chosen = db.execute(
                    "SELECT symbol, payload FROM audit WHERE day=? AND stage='RANKED' ORDER BY id LIMIT ?",
                    (status.session, json.loads(market[0])["cap"]),
                ).fetchall()
        finished = status.session != today or (run and run[0] == today and run[1] != "STARTED")
        for symbol, payload in chosen:
            size = json.loads(payload)["lot"]
            for key in status.strategies:
                status.position(key, key, symbol, size, "No fill" if finished else "Selected")
        fills = db.execute("SELECT strategy, symbol, lot, entry, status FROM trades WHERE entry_date=? ORDER BY symbol",
                           (status.session,))
        for key, symbol, size, price, state in fills:
            status.position(key, key, symbol, size, state.title(), price)
    return status


def cash_status(day, _):
    today = str(day)
    session = latest_file_date(OUTPUT, "session_", ".json", today)
    activity = "Waiting for a session update" if is_session(day) else "Scheduled NSE closure"
    status = PortfolioStatus("cash-equity", session, activity)
    if session:
        record = read_json(OUTPUT / f"session_{session}.json")
        if session == today:
            status.activity = f"Screen {record['screen_status'].lower()}"
        key = PORTFOLIOS["cash-equity"].strategies[0]
        for row in record["stocks"]:
            if row["status"] != "REJECTED":
                status.position(key, key, row["symbol"], row.get("quantity"),
                                row["status"].replace("_", " ").title(), row.get("entry_price"))
    return status


COLLECTORS = {"options": options_status, "closing-strength": closing_status, "cash-equity": cash_status}


def collect(stamp, groups, options_activity=None):
    statuses = []
    for group in dict.fromkeys(groups):
        try:
            statuses.append(COLLECTORS[group](stamp.date(), options_activity))
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            statuses.append(PortfolioStatus(group, "", f"Status data unavailable ({type(error).__name__})",
                                            available=False))
    return statuses


def show(stamp, statuses, sheet_message):
    use_color = sys.stdout.isatty()
    if use_color and sys.platform == "win32":
        import ctypes
        import msvcrt

        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
        mode = ctypes.c_ulong()
        kernel = ctypes.windll.kernel32
        use_color = kernel.GetConsoleMode(handle, ctypes.byref(mode)) and kernel.SetConsoleMode(handle, mode.value | 4)

    def color(message, code):
        return f"\033[{code}m{message}\033[0m" if use_color else message

    lines = ["", color(f"📊  {stamp:%Y-%m-%d %H:%M} IST  |  BTST paper trading", "1;36"),
             color(f"☁️  Google Sheets  {sheet_message}", "36")]
    for status in statuses:
        lines.append(color(f"🧭  {PORTFOLIOS[status.group].name}  |  {status.activity}", "1;34"))
        if not status.available:
            continue
        if status.session:
            lines.append(f"    Entry session {status.session}  |  Paper capital across variants INR {status.capital:,.2f}")
        empty = 0
        for key, strategy in status.strategies.items():
            if not strategy.positions:
                empty += 1
                continue
            label = strategy.name if strategy.name == key else f"{key} – {strategy.name}"
            marker, tint = ("✅", "32") if strategy.filled else ("⏳", "33")
            lines.append(color(f"    {marker} {label}  |  {strategy.description}  |  INR {strategy.capital:,.2f}", tint))
            for symbol, position in strategy.positions.items():
                lines.append(f"       {position.describe(symbol, options=status.group != 'cash-equity')}")
        if empty:
            label = "strategy" if empty == 1 else "strategies"
            lines.append(f"    {empty} {label} with no recorded picks")
    print_status("\n".join(lines))
