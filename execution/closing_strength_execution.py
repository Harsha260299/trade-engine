"""Closing Strength's next-session paper fills and stop monitoring."""
import json
import logging
from collections import deque
from datetime import timedelta

from core.scheduler import wait_or_stop, wait_until_time
from execution.charges import raw_option_result
from market_data.clock import now
from market_data.closing_strength_data import at, positive, require
from market_data.option_feed import depth_book
from reporting.strategy_events import show_stage
from risk.closing_protection import opening_observation, update_protection
from risk.profiles import NO_STOP

LOG = logging.getLogger(__name__)


def morning(data, day, calendar, repository, *, resume=False):
    require(calendar.is_session(day), "Not a trading session")
    deadline = at(day, 10, 10)
    if not resume:
        require(now() <= deadline, "Exit grace missed; do not invent fills")
    repository.validate_open_strategies()
    repository.mark_unfilled(day, stale=True)
    due = repository.due(day)
    if not due:
        repository.export()
        return
    if now() > deadline:
        finish_unfilled(repository, day, due)
        repository.export()
        return
    if now() > at(day, 9, 16, 5):
        repository.audit(day, "ALL", "STOP_MONITOR_DELAY", {
            "started": now().isoformat(),
            "reason": "Late startup; missed intraday prices and early execution cannot be reconstructed",
        })

    contracts = sorted({row["contract"] for row in due})
    with data.watch(day, contracts, segment="FNO", depth=True) as watch:
        due = watch_exits(data, watch, day, deadline, repository, due, contracts)
    finish_unfilled(repository, day, due)
    repository.export()


def watch_exits(data, watch, day, deadline, repository, due, contracts):
    time_exit = at(day, 10, 0)
    quote_targets = deque(contracts)
    next_opening_quote = {}
    last_depth = {}
    last_status = {}
    wait_until_time(at(day, 9, 16))
    while due and now() <= deadline:
        stamp = now()
        by_contract = {}
        opening = set()
        for row in due:
            contract = row["contract"]
            by_contract.setdefault(contract, []).append(row)
            if row["strategy"] != NO_STOP and "opening_gap_trigger" not in json.loads(row["details"] or "{}"):
                opening.add(contract)
        prices = watch.prices(by_contract, max_age=10, as_of=stamp)
        depths = watch.depth(by_contract, as_of=stamp)
        rest = {}
        # One optional quote per scheduled pass. Opening OHLC is only in
        # Quote. Missing depth can use the same bounded request budget.
        for _ in range(len(quote_targets)):
            contract = quote_targets[0]
            quote_targets.rotate(-1)
            if contract not in by_contract:
                continue
            needs_open = (stamp < time_exit and contract in opening
                          and stamp >= next_opening_quote.get(contract, stamp))
            if not needs_open and depths[contract].status == "fresh":
                continue
            if needs_open:
                next_opening_quote[contract] = stamp + timedelta(seconds=10)
            try:
                quote, received = data.quote(contract, background=True)
                if quote and received <= deadline:
                    rest[contract] = (quote, received)
            except Exception as error:
                LOG.warning("Exit quote %s: %s", contract, error)
            break

        for contract, rows in by_contract.items():
            if now() > deadline:
                break
            price, depth = prices[contract], depths[contract]
            status = price.status, depth.status
            if status != last_status.get(contract):
                repository.audit(day, rows[0]["symbol"], "EXIT_FEED_STATUS", {
                    "contract": contract, **price.price_fields(),
                    "depth_status": depth.status, "depth_at": depth.stamp.isoformat() if depth.stamp else None,
                })
                last_status[contract] = status
            quote, observed_at = rest.get(contract, ({}, stamp))
            opening_quote = rest.get(contract)
            if depth.status == "fresh" and depth.stamp >= at(day, 9, 15):
                if depth == last_depth.get(contract) and not quote:
                    continue
                last_depth[contract] = depth
                streamed = depth_book(depth.value)
                quote = {**quote, "bid_price": streamed["bid"], "bid_quantity": streamed["bid_qty"]}
                observed_at = depth.stamp
            if not quote:
                continue
            for row in rows:
                try:
                    _observe_exit(repository, row, day, time_exit, quote, observed_at,
                                  price.price_fields(), opening_quote)
                except Exception as error:
                    LOG.warning("Exit check %s %s: %s", contract, row["strategy"], error)
        due = repository.due(day)
        if due:
            wait_or_stop(2)
    return due


def finish_unfilled(repository, day, due):
    repository.mark_unfilled(day)
    outcomes = {}
    for row in due:
        outcomes.setdefault(row["strategy"], []).append((row["symbol"], "Unresolved | No executable exit"))
    show_stage("Exit", day, outcomes)


def _observe_exit(repository, row, day, time_exit, quote, stamp, feed_price, opening_quote):
    details = json.loads(row["details"] or "{}")
    details["exit_feed_ltp"] = feed_price
    strategy, entry, lot = row["strategy"], row["entry"], row["lot"]
    protected = strategy != NO_STOP
    if protected and opening_quote and stamp < time_exit and "opening_gap_trigger" not in details:
        try:
            details.update(opening_observation(*opening_quote, day, entry))
            repository.audit(day, row["symbol"], "OPENING_GAP_CHECK", details)
        except (ValueError, KeyError, TypeError, OverflowError):
            pass

    bid = quote.get("bid_price")
    quantity = quote.get("bid_quantity")
    update_protection(details, strategy if stamp < time_exit else NO_STOP, entry, lot, bid, quantity, stamp)
    repository.observe(row, details)

    trigger = details.get("stop_trigger_reason") if protected else None
    if trigger:
        reason = trigger + ("_DELAYED" if stamp >= time_exit else "")
    elif stamp >= time_exit:
        reason = "TIME_EXIT"
    else:
        return
    require(bid is not None and positive(bid) and quantity is not None and float(quantity) >= lot,
            "No executable bid / insufficient quantity")
    bid = float(bid)
    amounts = raw_option_result(entry, bid, lot)
    peak = details.get("peak_net_profit")
    if peak is not None:
        realized = amounts["net_pnl"]
        details["profit_giveback"] = round(max(0.0, peak - realized), 2)
        details["profit_capture_pct"] = round(100 * realized / peak, 2) if peak > 0 else None
    fees = {name: round(amount, 2) for name, amount in amounts.items()}
    repository.close_trade(row, details, fees, stamp, bid, reason)
    show_stage("Exit", day, {strategy: [(row["symbol"], f"Closed | INR {bid:,.2f} | {reason}")]})
