"""Run or report on the standalone cash-equity BTST forward test."""
import argparse
import json
import time
from dataclasses import asdict, replace
from datetime import date, time as clock_time, timedelta
from pathlib import Path

import btst_select as legacy

from . import execution, performance, scoring_engine, stock_ranker
from .config import DEFAULTS, OUTPUT, SESSION_CLOSE, SESSION_OPEN
from .data_loader import (DataUnavailable, GrowwData, SplitLedger, at, candles, complete_daily,
                          complete_intraday, is_session, load_universe, next_session, now,
                          prior_sessions, slots)
from .logger import Journal, read_json, write_json


def prepared_history(data, path, day, members, cfg, deadline):
    daily_days = prior_sessions(day, cfg.daily_sessions)
    intraday_days = prior_sessions(day, cfg.volume_sessions)
    end = at(daily_days[-1], SESSION_CLOSE)
    key = [day.isoformat(), [item.isoformat() for item in daily_days], cfg.volume_sessions, cfg.benchmark]
    cached = read_json(path)
    if cached is None or cached["key"] != key:
        cached = {"key": key, "history": {}, "errors": {}}
    history, errors = cached["history"], cached["errors"]

    def fetch(symbol):
        is_index = symbol == cfg.benchmark
        daily = data.history(symbol, at(daily_days[0], SESSION_OPEN), end, daily=True, deadline=deadline)
        complete_daily(daily, daily_days if not is_index else daily_days[-cfg.relative_sessions:], index=is_index)
        intraday = []
        if not is_index:
            intraday = data.history(symbol, at(intraday_days[0], SESSION_OPEN), end, deadline=deadline)
            by_time = candles(intraday)
            for prior in intraday_days:
                complete_intraday(by_time, slots(prior, SESSION_CLOSE))
        return {"daily": daily, "intraday": intraday}

    missing = [symbol for symbol in dict.fromkeys([cfg.benchmark, *members]) if symbol not in history]
    if not missing:
        return cached
    for symbol, (result, error) in data.map(missing, fetch).items():
        if error:
            errors[symbol] = error
        else:
            errors.pop(symbol, None)
            history[symbol] = result
    write_json(path, cached)
    return cached


def new_record(day, cfg, adjustment, rows, screen_status, benchmark_issue=None):
    return {
        "trade_date": day.isoformat(),
        "decision_timestamp": now().isoformat(),
        "signal_cutoff": at(day, cfg.signal_cutoff).isoformat(),
        "screen_status": screen_status,
        "benchmark_issue": benchmark_issue,
        "price_adjustment": adjustment,
        "config": json.loads(json.dumps(asdict(cfg), default=str)),
        "stocks": rows,
    }


def rejection(day, symbol, member, code, issue=None):
    return {"trade_date": day.isoformat(), "symbol": symbol, **member, "rank": None,
            "status": "REJECTED", "rejection_reasons": [code], "data_issue": issue}


def screen(data, prepared, day, members, cfg, ledger, adjustment, deadline):
    cutoff = at(day, cfg.signal_cutoff)
    today_slots = slots(day, cfg.signal_cutoff)
    daily_days = prior_sessions(day, cfg.daily_sessions)
    volume_days = prior_sessions(day, cfg.volume_sessions)
    previous_slots = [slots(prior, SESSION_CLOSE) for prior in volume_days]
    history = prepared["history"] if prepared else {}
    errors = prepared["errors"] if prepared else {}

    def today(symbol, *, index=False):
        for attempt in range(2):
            raw = data.history(symbol, at(day, SESSION_OPEN), cutoff, deadline=deadline)
            try:
                return complete_intraday(candles(raw, index=index), today_slots)
            except DataUnavailable:
                if attempt or now() + timedelta(seconds=2) >= deadline:
                    raise
                time.sleep(2)

    benchmark_return, benchmark_issue = None, None
    try:
        if cfg.benchmark not in history:
            raise DataUnavailable(errors.get(cfg.benchmark, "Benchmark history was not prepared"))
        reference = daily_days[-cfg.relative_sessions:]
        index_daily = complete_daily(history[cfg.benchmark]["daily"], reference, index=True)
        benchmark_return = today(cfg.benchmark, index=True)[-1].close / index_daily[0].close - 1
    except DataUnavailable as error:
        benchmark_issue = str(error)

    def evaluate(symbol):
        if symbol not in history:
            raise DataUnavailable(errors.get(symbol, "Prior-session history was not prepared"))
        if adjustment == "SPLIT_LEDGER" and ledger is None:
            raise DataUnavailable("split ledger is unavailable")
        if ledger is not None and adjustment == "SPLIT_LEDGER":
            ledger.check(symbol, daily_days[0], day)
        raw = history[symbol]
        daily = complete_daily(raw["daily"], daily_days)
        intraday = candles(raw["intraday"])
        previous = [complete_intraday(intraday, expected) for expected in previous_slots]
        current = today(symbol)
        if ledger is not None and adjustment == "SPLIT_LEDGER":
            daily = ledger.adjust(symbol, daily, day)
            previous = [ledger.adjust(symbol, session, day) for session in previous]
        return scoring_engine.evaluate(daily, previous, current, benchmark_return, cfg)

    results = data.map(list(members), evaluate)
    rows = []
    for symbol, member in members.items():
        result, error = results[symbol]
        if error is not None:
            rows.append(rejection(day, symbol, member, "DATA_UNAVAILABLE", error))
        else:
            rows.append({"trade_date": day.isoformat(), "symbol": symbol, **member, "rank": None,
                         "status": "REJECTED", **result})
    stock_ranker.rank(rows, cfg)
    return new_record(day, cfg, adjustment, rows, "SCREENED", benchmark_issue)


def read_ledger(path):
    if path is None:
        return None
    try:
        return SplitLedger.read(path)
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise DataUnavailable(f"Cannot read split ledger ({type(error).__name__})") from error


def load_cached(path, day):
    prepared = read_json(path)
    return prepared if prepared and prepared["key"][0] == day.isoformat() else None


def run(data, journal, cfg, adjustments, ledger_path):
    records = {date.fromisoformat(record["trade_date"]): record for record in journal.records()}
    path = journal.directory / "prepared.json"
    tried_preparation = set()
    retried = {}
    members = load_universe(cfg)
    legacy.log(f"Cash-equity BTST paper engine started for {len(members)} symbols")

    while True:
        tick = now()
        day = tick.date()
        record = records.get(day)
        entry = at(day, cfg.entry)
        entry_end = execution.entry_deadline(day, cfg.entry, cfg.entry_window_seconds)
        signal_ready = at(day, cfg.signal_cutoff) + timedelta(seconds=cfg.publish_delay_seconds)
        morning_exit = at(day, cfg.exit)
        slow_work_allowed = (not signal_ready - timedelta(minutes=2) <= tick < entry_end
                             and not morning_exit - timedelta(minutes=2) <= tick < morning_exit)
        live_exit = False
        ledger = None
        try:
            ledger = read_ledger(ledger_path)
        except DataUnavailable:
            pass  # The affected records retain the missing-data reason.

        for trade_day, previous in reversed(sorted(records.items())):
            if trade_day < day and any(row["status"] == "SELECTED" for row in previous["stocks"]):
                execution.record_entries(data, journal, previous)
            relevant = [row for row in previous["stocks"] if row["status"] in {"OPEN", "EXIT_UNAVAILABLE"}
                        or (row["status"] == "CLOSED" and "maximum_adverse_movement_pct" not in row)]
            if not relevant:
                continue
            exit_day = next_session(trade_day)
            exit_at = at(exit_day, clock_time.fromisoformat(previous["config"]["exit"]))
            live_end = exit_at + timedelta(seconds=max(previous["config"]["exit_quote_window_seconds"],
                                                       previous["config"]["publish_delay_seconds"]))
            if exit_at - timedelta(seconds=20) <= tick < live_end:
                live_exit = True
                execution.exit_rows(data, journal, previous, ledger)
            elif tick >= live_end and not live_exit and slow_work_allowed:
                if trade_day not in retried or tick >= retried[trade_day]:
                    execution.exit_rows(data, journal, previous, ledger)
                    retried[trade_day] = tick + timedelta(minutes=5)
                    if now() < signal_ready - timedelta(minutes=2) or now() >= entry_end:
                        execution.enrich_adverse_movement(data, journal, previous)

        if record and any(row["status"] == "SELECTED" for row in record["stocks"]):
            execution.record_entries(data, journal, record)
        elif is_session(day) and record is None:
            prep_until = at(day, cfg.signal_cutoff)
            if tick < morning_exit:
                prep_until = min(prep_until, morning_exit - timedelta(seconds=25))
            prep_window = at(day, cfg.prepare_from) <= tick < prep_until and not live_exit
            cache = load_cached(path, day) if signal_ready <= tick < entry else None
            if prep_window and (day, tick >= morning_exit) not in tried_preparation:
                prepared_history(data, path, day, members, cfg, prep_until)
                tried_preparation.add((day, tick >= morning_exit))
            elif signal_ready <= tick < entry:
                # Current candles are collected after 15:15. Only the finished
                # screen is committed and released for fills at the decision time.
                record = screen(data, cache, day, members, cfg, ledger, adjustments, entry)
                while now() < entry:
                    time.sleep(min(0.5, max(0, (entry - now()).total_seconds())))
                record["decision_timestamp"] = now().isoformat()
                journal.save(record)
                records[day] = record
                selected = sum(row["status"] == "SELECTED" for row in record["stocks"])
                unavailable = sum("DATA_UNAVAILABLE" in row["rejection_reasons"] for row in record["stocks"])
                legacy.log(f"Cash-equity BTST screened {len(members)} symbols: "
                           f"{selected} selected, {unavailable} missing usable data")
                execution.record_entries(data, journal, record)
            elif tick >= entry:
                rows = [rejection(day, symbol, member, "DECISION_WINDOW_MISSED")
                        for symbol, member in members.items()]
                record = new_record(day, cfg, adjustments, rows, "MISSED")
                journal.save(record)
                records[day] = record

        tick = now()
        near_entry = signal_ready - timedelta(seconds=10) <= tick < entry_end
        time.sleep(0.5 if near_entry or live_exit else 5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "report"))
    parser.add_argument("--nifty50-only", action="store_true", help="use only the local NIFTY 50 CSV")
    parser.add_argument("--split-ledger", type=Path, help="point-in-time split-factor JSON for raw candles")
    parser.add_argument("--provider-adjusted", action="store_true", help="use a verified split-adjusted candle feed")
    args = parser.parse_args(argv)
    journal = Journal(OUTPUT)
    if args.command == "report":
        print(json.dumps(performance.report(list(journal.records())), indent=2))
        return
    if not args.provider_adjusted and args.split_ledger is None:
        parser.error("run requires --split-ledger for raw history, or --provider-adjusted for a verified feed")
    if args.split_ledger is not None:
        try:
            read_ledger(args.split_ledger)
        except DataUnavailable as error:
            parser.error(str(error))
    cfg = replace(DEFAULTS, universes=(DEFAULTS.universes[0],)) if args.nifty50_only else DEFAULTS
    adjustment = "PROVIDER_ADJUSTED" if args.provider_adjusted else "SPLIT_LEDGER"
    try:
        with journal.lock():
            run(GrowwData(legacy.connect(), cfg), journal, cfg, adjustment, args.split_ledger)
    except KeyboardInterrupt:
        legacy.log("Cash-equity BTST paper engine stopped")


if __name__ == "__main__":
    main()
