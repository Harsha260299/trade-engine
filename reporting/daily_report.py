"""Cross-portfolio summary of the locally persisted paper records."""
import json
import sqlite3
from collections import Counter

from config.cash_equity import OUTPUT
from config.closing_strength import STATE
from reporting.performance import report as cash_report
from storage.session_journal import Journal
from storage.trade_repository import read_log


def build_report():
    option_rows = read_log()
    options = Counter()
    option_strategies = {}
    for row in option_rows:
        reason = row.get("ATM CE exit reason", "")
        if row.get("ATM CE exit premium (10:00 AM)"):
            status = "CLOSED"
        elif reason:
            status = "NO_FILL"
        else:
            status = "OPEN"
        options[status] += 1
        name = row.get("Strategy") or "Unknown strategy"
        key = row.get("Strategy ID") or name
        result = option_strategies.setdefault(key, {"name": name, "status_counts": Counter(),
                                                     "net_pnl": 0.0})
        result["status_counts"][status] += 1
        if status == "CLOSED":
            result["net_pnl"] += float(row.get("Net paper P&L (₹)")
                                       or row.get("Net P&L per lot after charges (₹)") or 0)
    for result in option_strategies.values():
        result["net_pnl"] = round(result["net_pnl"], 2)

    variants = {}
    db_path = STATE / "paper.sqlite"
    if db_path.is_file():
        from contextlib import closing

        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            for name, status, fees in connection.execute("SELECT strategy, status, fees FROM trades"):
                result = variants.setdefault(name, {"status_counts": {}, "net_pnl": 0.0})
                counts = result["status_counts"]
                counts[status] = counts.get(status, 0) + 1
                if fees and status == "CLOSED":
                    result["net_pnl"] += json.loads(fees).get("net_pnl") or 0
        for result in variants.values():
            result["net_pnl"] = round(result["net_pnl"], 2)

    return {"options": {"rows": len(option_rows), "status_counts": dict(options),
                        "by_strategy": option_strategies},
            "closing-strength": variants,
            "cash-equity": cash_report(list(Journal(OUTPUT).records()))}
