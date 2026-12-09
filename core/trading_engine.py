"""Unified entry point for paper trading and local reports."""
import argparse
import json
import logging
from contextlib import ExitStack, closing
from pathlib import Path

from config.cash_equity import OUTPUT
from config.closing_strength import DATA
from core.closing_lifecycle import ClosingLifecycle
from core.lifecycle_manager import OptionsLifecycle, closing_lock, keep_awake, option_lock
from core.minute_status import MinuteStatus
from core.option_lifecycle import manual_exit
from core.scheduler import run_workers
from core.strategy_registry import DEFAULT_PORTFOLIOS, PORTFOLIOS
from execution import option_execution
from execution.closing_strength_execution import morning
from market_data.clock import log, now
from market_data.closing_strength_data import ClosingData, prepare
from market_data.candle_manager import DataUnavailable
from market_data.groww_client import connect
from market_data.market_calendar import VerifiedCalendar
from reporting.daily_report import build_report
from reporting.minute_status import show
from storage.closing_trade_repository import ClosingTradeRepository
from storage.google_sheets import sync
from storage.session_journal import Journal
from strategies.cash_equity.btst_strategy import CashEquityStrategy, read_ledger
from strategies.closing_strength.strategy import afternoon
from strategies.momentum import selection


def add_cash_arguments(parser):
    parser.add_argument("--nifty50-only", action="store_true", help="limit the cash-equity universe to NIFTY 50")
    parser.add_argument("--split-ledger", type=Path, help="verified split-factor JSON for raw cash-equity history")
    parser.add_argument("--provider-adjusted", action="store_true", help="use verified adjusted cash-equity history")


def validate_cash(parser, args):
    if not args.provider_adjusted and args.split_ledger is None:
        parser.error("cash-equity requires --split-ledger for raw history or --provider-adjusted for a verified feed")
    if args.split_ledger is not None:
        try:
            read_ledger(args.split_ledger)
        except DataUnavailable as error:
            parser.error(str(error))


def run_engine(groups, args):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with ExitStack() as resources:
        if "options" in groups:
            resources.enter_context(option_lock())
        if "closing-strength" in groups:
            resources.enter_context(closing_lock())
        if "cash-equity" in groups:
            resources.enter_context(Journal(OUTPUT).lock())
        client = resources.enter_context(closing(connect()))
        workers = {}
        options = None
        if "options" in groups:
            options = OptionsLifecycle(client)
            workers["options"] = options.tick
            resources.callback(options.close)
        if "closing-strength" in groups:
            workers["closing-strength"] = ClosingLifecycle(client).tick
        if "cash-equity" in groups:
            workers["cash-equity"] = CashEquityStrategy(client, args).tick

        keep_awake()
        log(f"Paper engine started for {', '.join(workers)}. Press Ctrl+C to stop.")
        minute_status = MinuteStatus(tuple(workers), options)
        workers["minute-status"] = minute_status.tick
        if minute_status.sheet is not None:
            workers["minute-sheet"] = minute_status.sync_tick
        run_workers(workers, on_start=options.start if options is not None else None)
    log("Paper engine stopped.")


def closing_command(command):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with closing_lock(), ClosingTradeRepository() as repository:
        if command == "export":
            repository.export()
            return
        calendar = VerifiedCalendar(DATA / "calendar.json")
        day = now().date()
        with closing(connect()) as client:
            data = ClosingData(client)
            if command == "prepare":
                prepare(data, day, calendar)
            elif command == "afternoon":
                afternoon(data, day, calendar, repository)
            else:
                morning(data, day, calendar, repository)


def options_command(command, *, test=False):
    if command == "sync":
        sync()
    elif command == "exit":
        with closing(connect()) as client:
            manual_exit(client)
    elif command == "entry":
        with option_lock():
            option_execution.entry(connect())
    elif command == "check":
        option_execution.check(connect())
    elif command == "prepare":
        with option_lock():
            selection.prepare(connect())
    elif command == "select":
        with option_lock():
            selection.select(connect(), test=test)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    execute = commands.add_parser("run", help="run the daily paper trading schedule")
    execute.add_argument("--strategy", choices=PORTFOLIOS, action="append",
                         help="run only this portfolio, repeat to run multiple")
    add_cash_arguments(execute)
    commands.add_parser("strategies", help="list portfolios and strategy IDs")
    commands.add_parser("report", help="read the local paper-trade report")
    status = commands.add_parser("status", help="show the latest paper-trading status")
    status.add_argument("--strategy", choices=PORTFOLIOS, action="append",
                        help="show this portfolio, repeat to show multiple")
    status.add_argument("--sync", action="store_true", help="also upload this status to Google Sheets")
    commands.add_parser("check", help="check Groww market data and option quotes")
    commands.add_parser("sync", help="sync the options trade log to Google Sheets")
    commands.add_parser("prepare", help="prepare the momentum and regime history cache")
    select = commands.add_parser("select", help="screen momentum, MACD and regime candidates")
    select.add_argument("--test", action="store_true", help="write separate test screen and pick files")
    commands.add_parser("entry", help="run the options paper-entry window manually")
    commands.add_parser("exit", help="run the options paper-exit window manually")
    closing = commands.add_parser("closing-strength", help="run a manual Closing Strength task")
    closing.add_argument("task", choices=("prepare", "afternoon", "morning", "export"))
    args = parser.parse_args(argv)

    if args.command in (None, "run"):
        groups = getattr(args, "strategy", None)
        cash_adjusted = getattr(args, "provider_adjusted", False) or getattr(args, "split_ledger", None) is not None
        if groups is None:
            groups = (*DEFAULT_PORTFOLIOS, "cash-equity") if cash_adjusted else DEFAULT_PORTFOLIOS
        if "cash-equity" in groups:
            validate_cash(execute, args)
        elif getattr(args, "nifty50_only", False) or cash_adjusted:
            execute.error("cash-equity flags require the cash-equity portfolio")
        run_engine(groups, args)
    elif args.command == "strategies":
        for key, portfolio in PORTFOLIOS.items():
            print(f"{key} ({portfolio.name})")
            print("  " + ", ".join(portfolio.strategies))
    elif args.command == "report":
        print(json.dumps(build_report(), indent=2))
    elif args.command == "status":
        reporter = MinuteStatus(args.strategy or DEFAULT_PORTFOLIOS)
        snapshot = reporter.snapshot()
        synced = reporter.publish(*snapshot) if args.sync else None
        sheet_message = reporter.sheet_message if args.sync or reporter.sheet is None else "Configured"
        show(*snapshot, sheet_message)
        if synced is False:
            raise SystemExit(1)
    elif args.command == "closing-strength":
        try:
            closing_command(args.task)
        except (ValueError, OSError, KeyError) as error:
            closing.error(str(error))
    else:
        options_command(args.command, test=getattr(args, "test", False))
