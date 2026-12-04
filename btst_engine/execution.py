"""Record paper fills, charge estimates and the next-session outcome."""
import math
from datetime import date, datetime, time, timedelta

from .config import BAR, SESSION_CLOSE, SESSION_OPEN, Fees
from .data_loader import DataUnavailable, at, candles, complete_intraday, next_session, now, slots


def entry_deadline(day, entry, window_seconds):
    return min(at(day, entry) + timedelta(seconds=window_seconds), at(day, SESSION_CLOSE))


def observed_quote(data, symbol, target, deadline, max_age):
    quote = data.quote(symbol, deadline=deadline)
    observed = now()
    if not max(target, observed - timedelta(seconds=max_age)) <= quote.timestamp <= min(observed, deadline):
        raise DataUnavailable("exchange quote is stale or outside the paper fill window")
    return quote


def record_entries(data, journal, record):
    day = date.fromisoformat(record["trade_date"])
    config = record["config"]
    entry = time.fromisoformat(config["entry"])
    target = at(day, entry)
    if now() < target:
        return
    deadline = entry_deadline(day, entry, config["entry_window_seconds"])
    pending = [row for row in record["stocks"] if row["status"] == "SELECTED"]
    if not pending:
        return
    fills = {}
    if now() < deadline:
        fills = data.map([row["symbol"] for row in pending],
                         lambda symbol: observed_quote(data, symbol, target, deadline,
                                                       config["max_quote_age_seconds"]))
    for row in pending:
        quote, error = fills.get(row["symbol"], (None, "paper entry window missed"))
        if quote is None and now() < deadline:
            row["entry_issue"] = error
            continue
        if quote is None:
            row.update(status="ENTRY_MISSED", entry_issue=error)
            continue
        quantity = max(1, math.floor(config["paper_capital_per_stock"] / quote.price))
        row.pop("entry_issue", None)
        row.update(status="OPEN", entry_price=quote.price, entry_timestamp=quote.timestamp.isoformat(),
                   entry_source="EXCHANGE_LAST_TRADE", quantity=quantity,
                   expected_exit_date=next_session(day).isoformat())
    journal.save(record)


def charges(buy, sell, fees):
    """Estimate brokerage and cash-delivery charges for the two paper fills."""
    def brokerage(value):
        return min(max(fees.brokerage_rate * value, fees.brokerage_min), fees.brokerage_max,
                   fees.brokerage_cap_rate * value)

    turnover = buy + sell
    amounts = {
        "brokerage": brokerage(buy) + brokerage(sell),
        "exchange": turnover * fees.exchange,
        "sebi": turnover * fees.sebi,
        "ipft": turnover * fees.ipft,
        "depository": fees.depository_fee + (fees.broker_dp_fee if sell >= fees.broker_dp_min_sale else 0),
        "stt": turnover * fees.stt,
        "stamp_duty": buy * fees.stamp_buy,
    }
    amounts["gst"] = fees.gst * sum(amounts[key] for key in ("brokerage", "exchange", "sebi", "ipft", "depository"))
    return {name: round(value, 2) for name, value in amounts.items()}


def completed_exit(data, symbol, day, exit_time):
    boundary = at(day, exit_time)
    requested = boundary - BAR
    raw = data.history(symbol, requested, boundary)
    bar = complete_intraday(candles(raw), [requested])[0]
    if bar.volume <= 0:
        raise DataUnavailable("Exit fallback candle has no traded volume")
    return bar.close, boundary, "COMPLETED_15_MINUTE_CLOSE"


def adverse_movement(data, row, exit_stamp, exit_time, *, adjusted_history):
    """Measure adverse excursion from completed bars within the holding period."""
    entry = row["entry_price"]
    start = at(exit_stamp.date(), SESSION_OPEN)
    boundary = at(exit_stamp.date(), exit_time)
    morning = complete_intraday(candles(data.history(row["symbol"], start, boundary)),
                                slots(exit_stamp.date(), exit_time))
    # Compare times in local IST and skip the partially held entry minute.
    start = datetime.fromisoformat(row["entry_timestamp"])
    minute = timedelta(minutes=1)
    first = start.replace(second=0, microsecond=0)
    first += minute if first < start else timedelta()
    close = at(start.date(), SESSION_CLOSE)
    expected = [first + i * minute for i in range((close - first) // minute)]
    entry_bars = complete_intraday(candles(data.minute_history(row["symbol"], first, close)), expected) if expected else []
    factor = row["overnight_split_factor"]
    entry_bar_factor = factor if adjusted_history else 1
    lows = [entry, row["exit_price"] / factor, *(bar.low / factor for bar in morning),
            *(bar.low / entry_bar_factor for bar in entry_bars)]
    return min(lows) / entry - 1


def exit_rows(data, journal, record, ledger):
    entry_day = date.fromisoformat(record["trade_date"])
    exit_day = next_session(entry_day)
    # Use the entry session's recorded exit time and fee schedule on restart.
    config = record["config"]
    exit_time = time.fromisoformat(config["exit"])
    fees = Fees(**config["fees"])
    target = at(exit_day, exit_time)
    publish_at = target + timedelta(seconds=config["publish_delay_seconds"])
    deadline = target + timedelta(seconds=config["exit_quote_window_seconds"])
    opened = [row for row in record["stocks"] if row["status"] in {"OPEN", "EXIT_UNAVAILABLE"}]
    if not opened or now() < target:
        return

    def quote(symbol):
        observed = observed_quote(data, symbol, target, deadline, config["max_quote_age_seconds"])
        return observed.price, observed.timestamp, "EXCHANGE_LAST_TRADE"

    missing = [row["symbol"] for row in opened if "exit_price" not in row]
    observed = data.map(missing, quote) if missing and now() < deadline else {}
    if now() >= max(deadline, publish_at):
        to_recover = [symbol for symbol in missing if observed.get(symbol, (None,))[0] is None]
        observed.update(data.map(to_recover, lambda symbol: completed_exit(data, symbol, exit_day, exit_time)))

    for row in opened:
        row["expected_exit_date"] = exit_day.isoformat()
        if "exit_price" not in row:
            fill, error = observed.get(row["symbol"], (None, None))
            if fill is None:
                if now() >= max(deadline, publish_at):
                    row.update(status="EXIT_UNAVAILABLE", exit_issue=error or "No usable exit data at cutoff")
                continue
            price, stamp, source = fill
            row.update(exit_timestamp=stamp.isoformat(), exit_price=price, exit_source=source)
    journal.save(record)

    for row in opened:
        if "exit_price" not in row:
            continue
        symbol = row["symbol"]
        split_factor = 1
        if ledger is not None:
            try:
                ledger.check(symbol, entry_day, exit_day)
            except DataUnavailable as error:
                row.update(status="EXIT_UNAVAILABLE", exit_issue=str(error))
                continue
            split_factor = ledger.factors.get((symbol, exit_day), 1)
        elif record["price_adjustment"] == "SPLIT_LEDGER":
            row.update(status="EXIT_UNAVAILABLE", exit_issue="split ledger required to calculate overnight P&L")
            continue
        buy = row["entry_price"] * row["quantity"]
        sell_quantity = row["quantity"] / split_factor
        sell = row["exit_price"] * sell_quantity
        fee_items = charges(buy, sell, fees)
        total_cost = round(sum(fee_items.values()), 2)
        row.pop("exit_issue", None)
        row.update(status="CLOSED", exit_quantity=sell_quantity, overnight_split_factor=split_factor,
                   gross_pnl_pct=(sell / buy - 1) * 100, costs=fee_items, total_cost=total_cost,
                   net_pnl=round(sell - buy - total_cost, 2), net_pnl_pct=(sell - buy - total_cost) / buy * 100)
    journal.save(record)


def enrich_adverse_movement(data, journal, record):
    exit_time = time.fromisoformat(record["config"]["exit"])
    for row in record["stocks"]:
        if row["status"] != "CLOSED" or "maximum_adverse_movement_pct" in row:
            continue
        try:
            stamp = datetime.fromisoformat(row["exit_timestamp"])
            adverse = adverse_movement(data, row, stamp, exit_time,
                                       adjusted_history=record["price_adjustment"] == "PROVIDER_ADJUSTED")
        except DataUnavailable as error:
            row["adverse_data_issue"] = str(error)
        else:
            row.pop("adverse_data_issue", None)
            row["maximum_adverse_movement_pct"] = adverse * 100
        journal.save(record)
