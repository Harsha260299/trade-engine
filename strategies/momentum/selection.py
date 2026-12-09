"""Prepare shared market data and run the registered options strategies."""
import csv
import json
import math
import os
import time
from datetime import date, datetime, timedelta

from config.cash_equity import SESSION_CLOSE, SESSION_OPEN
from config.momentum import (
    MAX_LOT, MOMENTUM_DAYS, REGIME_BAR, REGIME_CUTOFF,
    REGIME_SCAN_DEADLINE, REGIME_SCAN_FROM, REGIME_WARM_DEADLINE, SELECTION_PRICE_AS_OF,
)
from config.settings import BASE, IST, OUT_DIR
from core.strategy_registry import OPTION_RULES
from market_data.candle_manager import candle_timestamp, daily_candles, daily_closes, timestamp
from market_data.clock import log, now
from reporting.strategy_events import show_stage
from market_data.groww_client import retry
from market_data.instrument_manager import company_names, instruments, lot_sizes
from market_data.market_calendar import at, is_session
from market_data.universe_manager import load_universe
from storage.session_journal import read_json, replace_file, write_json
from strategies.momentum.macd_filters import evaluate, indicator_state
from strategies.regimes import strategy as regimes


def check(groww):
    today = now().date()
    closes = daily_closes(groww, "RELIANCE", today)
    state = indicator_state(list(closes.values()))
    ltp = groww.get_ltp(segment=groww.SEGMENT_CASH,
                        exchange_trading_symbols="NSE_RELIANCE")
    price = ltp["NSE_RELIANCE"]
    result = evaluate(state, price)
    log(f"RELIANCE candles={len(closes)} last={max(closes)} ltp={price}")
    log(f"MACD={result['macd']:.4f} signal={result['signal']:.4f} "
        f"histogram={result['histogram']:.4f} (compare with Groww's chart)")


# ----- Command: prepare -----
# Slow work done before entry: history, 30-day-old close, EMAs and lot sizes.
def load_prepared():
    return read_json(OUT_DIR / "prepared.json")


def preparation_ready(data, day):
    return bool(data and data["date"] == str(day) and not data["failed"]
                and data.get("preparation", {}).get("status", "COMPLETE") == "COMPLETE")


def prepare(groww, stop_check=None):
    today = now().date()
    members = load_universe()
    stocks, rejected, failed = {}, {}, []
    latest = ""
    processed = 0

    def checkpoint(status):
        write_json(OUT_DIR / "prepared.json", {
            "date": str(today), "last_candle": latest, "stocks": stocks,
            "rejected": rejected, "failed": failed,
            "preparation": {"status": status, "processed": processed,
                            "total": len(members), "updated_at": now().isoformat(timespec="seconds")},
        })

    next_checkpoint = time.monotonic() + 10

    def progress(count):
        nonlocal processed, next_checkpoint
        processed = count
        if time.monotonic() >= next_checkpoint or (count and count % 25 == 0):
            checkpoint("COLLECTING")
            next_checkpoint = time.monotonic() + 10

    checkpoint("COLLECTING")
    try:
        latest = collect_history(groww, today, members, stocks, rejected, failed, stop_check, progress)
    except KeyboardInterrupt:
        checkpoint("INTERRUPTED")
        raise
    except (Exception, SystemExit):
        checkpoint("ERROR")
        raise
    checkpoint("INCOMPLETE" if failed else "COMPLETE")
    log(f"history cached={len(stocks)} rejected={rejected} failed={failed}")
    log(f"Historical daily candles through {latest}. "
        "Momentum and MACD selection will add today's latest completed one-minute close.")


def collect_history(groww, today, members, stocks, rejected, failed, stop_check, progress):
    # Stocks are ready to screen, rejections lack sufficient history, and failed requests block selection.
    table = instruments(groww, today)
    lots = lot_sizes(table, today)
    names = company_names(table)
    for number, (symbol, universes) in enumerate(members.items(), 1):
        progress(number - 1)
        if stop_check is not None:
            stop_check()
        try:
            daily = daily_candles(groww, symbol, today)
            closes = {day: float(bar[2]) for day, bar in daily.items()}
        except Exception:
            failed.append(symbol)
            continue
        # Close from 30 calendar days ago, or the last trading day before that.
        cutoff = today - timedelta(days=MOMENTUM_DAYS)
        old_days = [day for day in closes if day <= cutoff]
        if not old_days:
            rejected[symbol] = "no historical close 30 days ago"
            continue
        old_day = max(old_days)
        stocks[symbol] = {
            "universes": universes,
            "company": names.get(symbol, symbol),
            "lot_size": lots.get(symbol),  # None = no F&O call contract
            "candles": len(closes),
            "old_date": str(old_day),
            "old_close": closes[old_day],
            "last_date": str(max(closes)),
            "last_close": list(closes.values())[-1],
            **indicator_state(list(closes.values())),
        }
        if 0 < lots.get(symbol, 0) <= MAX_LOT and regimes.parent_index(universes):
            stocks[symbol]["regime_daily"] = {
                str(day): bar for day, bar in list(daily.items())[-regimes.DAILY_HISTORY:]
            }
        if number % 25 == 0:
            log(f"prepared {number}/{len(members)}")

    progress(len(members))
    # If no stock matched an F&O contract, the symbol formats probably differ;
    # the rule book strategies would silently pick nothing.
    fno = sum(1 for s in stocks.values() if s["lot_size"])
    log(f"stocks with F&O call contracts: {fno}/{len(stocks)}")
    if fno == 0:
        raise SystemExit("No stock matched an F&O contract; check symbols")

    # Every stock must end on the same completed candle.
    latest = max((s["last_date"] for s in stocks.values()), default="")
    failed += [k for k, s in stocks.items() if s["last_date"] != latest]
    return latest


# ----- Command: select -----
def cutoff_prices(groww, symbols, cutoff, stop_check, *, deadline=None):
    """Find the latest same-session close from a full minute by the cutoff."""
    session_start = at(cutoff.date(), SESSION_OPEN)
    last_complete = cutoff - timedelta(minutes=1)
    recent_start = max(session_start, cutoff - timedelta(minutes=2))
    end = cutoff.strftime("%Y-%m-%d %H:%M:%S")

    def find_close(symbol, window_start):
        response = retry(
            lambda: groww.get_historical_candles(
                exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH,
                groww_symbol=f"NSE-{symbol}",
                start_time=window_start.strftime("%Y-%m-%d %H:%M:%S"), end_time=end,
                candle_interval=groww.CANDLE_INTERVAL_MIN_1, timeout=4,
            ),
            f"{cutoff:%H:%M} cutoff {symbol}", attempts=2, client=groww,
        )
        latest = None
        for candle in response.get("candles") or []:
            try:
                stamp = timestamp(candle[0])
                close = float(candle[4])
            except (AttributeError, IndexError, TypeError, ValueError, OverflowError, OSError):
                continue
            if (session_start <= stamp <= last_complete
                    and (latest is None or stamp > latest[1]) and math.isfinite(close) and close > 0):
                latest = (close, stamp)
        return latest

    prices = {}
    for index, symbol in enumerate(symbols, 1):
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            raise SystemExit(f"{cutoff:%H:%M} prices incomplete at 15:29 IST. Entry skipped.")
        try:
            latest = find_close(symbol, recent_start)
            if latest is None and recent_start > session_start:
                time.sleep(0.3)
                latest = find_close(symbol, session_start)
        except Exception:
            latest = None  # retry() logged the failure
        if latest is not None:
            prices[symbol] = latest
        if index % 25 == 0 or index == len(symbols):
            log(f"Intraday candle collection: checked {index}/{len(symbols)} stocks, "
                f"found a same-session candle for {len(prices)}")
        time.sleep(0.3)
    return prices


def regime_snapshot_path(today):
    return OUT_DIR / f"regimes_{today}.json"


def regime_intraday(groww, symbol, cutoff, *, index=False):
    """Read only completed, regular-session 15-minute candles through the cutoff."""
    today = cutoff.date()
    start = today if index else today - timedelta(days=45)
    response = retry(
        lambda: groww.get_historical_candles(
            exchange=groww.EXCHANGE_NSE, segment=groww.SEGMENT_CASH,
            groww_symbol=f"NSE-{symbol}", start_time=f"{start} 09:15:00",
            end_time=f"{cutoff:%Y-%m-%d %H:%M:%S}",
            candle_interval=groww.CANDLE_INTERVAL_MIN_15, timeout=4,
        ),
        f"15-minute history {symbol}", attempts=1, client=groww,
    )
    session_start = cutoff.replace(hour=9, minute=15)
    slots = [(session_start + i * REGIME_BAR).time()
             for i in range((cutoff - session_start) // REGIME_BAR)]
    days = {}
    for candle in response.get("candles") or []:
        try:
            stamp = candle_timestamp(candle[0])
            bar = regimes.price_range(candle[2:5])
            if bar is None or stamp.date() > today or stamp.time() not in slots:
                continue
            if index:
                if stamp.date() == today and stamp.time() == slots[-1]:
                    return bar[2]
                continue
            open_price, volume = float(candle[1]), float(candle[5])
        except (AttributeError, IndexError, TypeError, ValueError, OverflowError, OSError):
            continue
        if bar[1] <= open_price <= bar[0] and math.isfinite(volume) and volume >= 0:
            days.setdefault(stamp.date(), {})[stamp.time()] = (open_price, *bar, volume)
    if index:
        return None
    return {day: [bars[slot] for slot in slots] for day, bars in days.items()
            if all(slot in bars for slot in slots)}


def prepare_regimes(groww, today, stop_check=None, *, deadline=None, save_snapshot=True):
    """Cache the cutoff screen so entry can rank the new strategies quickly."""
    path = regime_snapshot_path(today)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log("Regime snapshot unreadable; rebuilding if time allows")
    cutoff = datetime.fromisoformat(f"{today}T{REGIME_CUTOFF}").replace(tzinfo=IST)
    if now() < cutoff or (deadline is not None and now() >= deadline):
        return None
    data = load_prepared()
    if not preparation_ready(data, today):
        return None

    candidates = {symbol: stock for symbol, stock in data["stocks"].items()
                  if 0 < (stock["lot_size"] or 0) <= MAX_LOT
                  and regimes.parent_index(stock["universes"])}
    log(f"Regime scan: checking {len(candidates)} eligible stocks with data through 15:00 IST")
    benchmarks, rows, excluded = {}, {}, {}
    cutoff_markets = {regimes.parent_index(stock["universes"]) for stock in candidates.values()}
    for parent, code in regimes.BENCHMARKS.items():
        if parent not in cutoff_markets:
            continue
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            break
        try:
            closes = {day: float(bar[2]) for day, bar in
                      daily_candles(groww, code, today, ranges=1, timeout=4).items()}
            reference_days = list(closes)[-regimes.LOOKBACK:]
            price = regime_intraday(groww, code, cutoff, index=True)
            if (price is not None and len(reference_days) == regimes.LOOKBACK
                    and reference_days[-1].isoformat() == data["last_candle"]
                    and all(math.isfinite(closes[day]) and closes[day] > 0 for day in reference_days)):
                benchmarks[parent] = (reference_days, {**closes, today: price})
            else:
                log(f"Regime scan: missing cutoff or daily history for {parent}")
        except Exception as error:
            log(f"Regime scan: {parent} data unavailable ({type(error).__name__})")
        time.sleep(0.3)

    if candidates and not benchmarks:
        log("Regime scan could not confirm any parent benchmark")
        return None

    for count, (symbol, stock) in enumerate(candidates.items(), 1):
        if stop_check is not None:
            stop_check()
        if deadline is not None and now() >= deadline:
            log(f"Regime scan paused at {count - 1}/{len(candidates)}; complete cutoff screen unavailable")
            return None
        parent = regimes.parent_index(stock["universes"])
        metrics = None
        if parent in benchmarks:
            reference_days, index_closes = benchmarks[parent]
            try:
                cached_daily = stock.get("regime_daily")
                if cached_daily is None:  # support a preparation cache made before regimes were added
                    history = daily_candles(groww, symbol, today, ranges=1, timeout=4)
                else:
                    history = {date.fromisoformat(day): bar for day, bar in cached_daily.items()}
                history = {day: bar for day, raw in history.items()
                           if (bar := regimes.price_range(raw)) is not None}
                if history and max(history).isoformat() == stock["last_date"]:
                    sessions = regime_intraday(groww, symbol, cutoff)
                    metrics = regimes.evaluate(history, sessions, today, reference_days, index_closes)
            except Exception as error:
                log(f"Regime scan: {symbol} data unavailable ({type(error).__name__})")
            time.sleep(0.3)

        if metrics is not None:
            rows[symbol] = {"regime_parent_index": parent, **metrics}
        else:
            excluded[symbol] = ("incomplete daily or intraday history" if parent in benchmarks
                                else f"{parent} benchmark unavailable")
        if count % 25 == 0 or count == len(candidates):
            log(f"Regime scan: checked {count}/{len(candidates)}; complete data for {len(rows)}")

    payload = {"cutoff": f"{cutoff:%Y-%m-%d %H:%M:%S}", "stocks": rows, "excluded": excluded}
    if save_snapshot and (rows or not candidates):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        os.replace(temp, path)
    log(f"Regime scan ready: {len(rows)} complete, {len(excluded)} excluded for missing data")
    return payload


def selection_ready(path):
    if not path.exists():
        return False
    with path.open(newline="", encoding="utf-8") as handle:
        rows = csv.DictReader(handle)
        if not {SELECTION_PRICE_AS_OF, "regime_close_strength"}.issubset(rows.fieldnames or []):
            return False
        return all(row.get("strategy_id") and row.get("strategy") and row.get("symbol")
                   and row.get("stop_loss") in ("Yes", "No")
                   and row.get("trailing_stop_loss") in (None, "", "Yes", "No") for row in rows)


def select(groww, test, stop_check=None):
    started = now()
    day = started.date()
    today = str(day)
    if not is_session(day):
        raise SystemExit("Not a trading day")
    if not test:
        if not "15:20" <= f"{started:%H:%M}" < "15:29":
            raise SystemExit("Outside 15:20-15:29 IST. Use --test.")

    # Freeze one time for the whole scan, even if candles arrive while it runs.
    cutoff = min(started.replace(second=0, microsecond=0), at(day, SESSION_CLOSE))
    if cutoff <= at(day, SESSION_OPEN):
        raise SystemExit("Today's first one-minute candle completes at 09:16 IST.")

    # Test runs write separate files and never replace a real selection.
    prefix = "TEST_" if test else ""
    path = OUT_DIR / f"{prefix}picks_{today}.csv"
    if not test and selection_ready(path):
        raise SystemExit(f"{path.name} already exists; not overwriting")

    # Refuse to run on old or incomplete preparation.
    data = load_prepared()
    if not data or data["date"] != today:
        raise SystemExit("prepared.json is not from today. Run prepare.")
    if not preparation_ready(data, today):
        detail = data.get("preparation", {}).get("status", "INCOMPLETE")
        raise SystemExit(f"Preparation {detail.lower()}. Failed symbols: {data['failed']}")

    symbols = list(data["stocks"])
    last_candle = data.get("last_candle")
    through = f" through {last_candle}" if last_candle else ""
    log(f"Momentum and MACD selection for {today}: loaded completed daily candles{through} "
        f"from prepared.json. Fetching today's completed one-minute candles through {cutoff:%H:%M} IST "
        f"for {len(symbols)} stocks.")
    deadline = None if test else cutoff.replace(hour=15, minute=29)
    prices = cutoff_prices(groww, symbols, cutoff, stop_check, deadline=deadline)

    regime_cutoff = datetime.fromisoformat(f"{today}T{REGIME_CUTOFF}").replace(tzinfo=IST)
    regime_data = None
    if started >= regime_cutoff:
        deadline = None if test else datetime.fromisoformat(
            f"{today}T{REGIME_SCAN_DEADLINE}").replace(tzinfo=IST)
        regime_data = prepare_regimes(groww, day, stop_check, deadline=deadline,
                                      save_snapshot=not test)
        if regime_data is None:
            log("Regime screen unavailable for this entry window")
    regime_rows = regime_data["stocks"] if regime_data else {}
    regime_excluded = regime_data["excluded"] if regime_data else {}
    missing = [s for s in symbols if s not in prices and
               (data["stocks"][s]["lot_size"] or math.inf) <= MAX_LOT]
    if missing:
        if not regime_rows:
            raise SystemExit(f"No selection: required prices missing for {', '.join(missing)}")
        log(f"One-minute strategy screens skipped: required prices missing for {', '.join(missing)}")
    snapshot = f"{now():%Y-%m-%d %H:%M:%S}"
    if not test and snapshot[11:16] >= "15:29":
        raise SystemExit(f"{cutoff:%H:%M} prices arrived after the selection window")

    def build_row(symbol, price, candle_start, as_of):
        stock = data["stocks"][symbol]
        return {
            "symbol": symbol, "company": stock["company"],
            "universes": stock["universes"], "price": price,
            SELECTION_PRICE_AS_OF: f"{as_of:%Y-%m-%d %H:%M:%S}",
            "selection_candle_start_ist": f"{candle_start:%Y-%m-%d %H:%M:%S}",
            "prev_close": stock["last_close"],
            "day_change": price / stock["last_close"] - 1,
            "lot_size": stock["lot_size"], "candles": stock["candles"],
            "old_date": stock["old_date"], "old_close": stock["old_close"],
            "momentum": price / stock["old_close"] - 1,
            **evaluate(stock, price),
        }

    rows = [build_row(symbol, price, stamp, stamp + timedelta(minutes=1))
            for symbol, (price, stamp) in prices.items()]
    for row in rows:
        if abs(row["day_change"]) > 0.20:
            log(f"CHECK {row['symbol']}: moved over 20% from last close (split/bonus?)")

    regime_bar_end = regime_cutoff - (regime_cutoff - at(day, SESSION_OPEN)) % REGIME_BAR
    regime_screen = [build_row(symbol, metrics["regime_price"], regime_bar_end - REGIME_BAR,
                               regime_bar_end) | metrics
                     for symbol, metrics in regime_rows.items()]
    sources = {"regime": regimes.rank(regime_screen)}
    if not missing:
        log(f"Ranking {len(rows)} stocks using {today} intraday closes for momentum and MACD.")
        sources["minute"] = rows
    outcomes, output = {}, []
    for strategy in OPTION_RULES:
        if strategy.source not in sources:
            continue
        if stop_check is not None:
            stop_check()
        results = outcomes[f"{strategy.strategy_id} | {strategy.name}"] = []
        for pick in strategy.select(sources[strategy.source]):
            details = json.dumps(pick["strategy_details"], ensure_ascii=False) if "strategy_details" in pick else ""
            results.append((pick["symbol"], f"Selected | {details}" if details else "Selected"))
            record = {
                "strategy_id": strategy.strategy_id, "strategy": strategy.name,
                "stop_loss": "Yes" if strategy.stop_loss else "No",
                "trade_date": today, "entry_timestamp": snapshot,
                "trailing_stop_loss": "Yes" if strategy.trailing_stop_loss else "No",
                "uses_momentum_filter": "Yes" if strategy.uses_momentum_filter else "Not applied",
                "strategy_details": details,
                "universe": pick.get("universe") or pick["universes"][0],
                "universe_priority": pick.get("universe_priority", ""),
                "momentum_rank": pick.get("momentum_rank", ""),
            }
            record.update((key, value) for key, value in pick.items()
                          if key != "universes" and key not in record)
            output.append(record)

    # Full screen, kept so any selection can be audited later.
    screen = OUT_DIR / f"{prefix}screen_{today}.csv"
    regime_by_symbol = {r["symbol"]: r for r in regime_screen}
    screen_rows = {r["symbol"]: r for r in rows}
    for symbol, r in regime_by_symbol.items():
        screen_rows.setdefault(symbol, r.copy()).update(
            {k: v for k, v in r.items() if k.startswith("regime_")})
        screen_rows[symbol]["regime_data_status"] = "ready"
    for symbol, reason in regime_excluded.items():
        if symbol in screen_rows:
            screen_rows[symbol]["regime_data_status"] = reason
    screen_fields = list(dict.fromkeys(k for r in screen_rows.values() for k in r))
    with open(screen, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=screen_fields or ["symbol", SELECTION_PRICE_AS_OF])
        writer.writeheader()
        writer.writerows(screen_rows.values())

    fields = list(dict.fromkeys(k for r in output for k in r))
    for field in ("strategy_id", "strategy", "trade_date", SELECTION_PRICE_AS_OF, "regime_close_strength"):
        if field not in fields:
            fields.append(field)
    temp = path.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(output)
    replace_file(temp, path)
    show_stage("Selection test" if test else "Selection", today, outcomes, persist=True)
    log(f"saved {path.name} in {(now() - started).total_seconds():.1f}s, "
        f"with a momentum and MACD cutoff of {cutoff:%Y-%m-%d %H:%M:%S} IST")
