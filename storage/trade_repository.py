"""Legacy options CSV schema and atomic paper trade writes."""
import csv
from io import StringIO

from config.settings import OUT_DIR
from risk import trailing_stoploss as trailing
from storage.session_journal import replace_file

LOG_FILE = OUT_DIR / "trade_log.csv"
TRAILING_STOP_APPLIED = "Trailing stop-loss applied"


# Column names copied from the existing Log tab, in the same order.
SHEET_COLUMNS = [
    "Entry date", "Exit date", "Company name", "NSE trade code", "Strategy",
    "Universe", "Day change at stock check", "30-day momentum %", "Lot size",
    "Option type", "ATM CE strike (traded)", "Option expiry",
    "ATM CE entry premium (3:25 PM)", "ATM CE exit premium (10:00 AM)",
    "ATM CE exit reason",
    "Investment per lot (₹, ATM CE entry premium × lot size)",
    "ATM CE P&L per lot (₹, on premium)", "Brokerage per lot (₹, buy + sell)",
    "STT per lot (₹)", "NSE transaction charges per lot (₹)",
    "SEBI turnover charges per lot (₹)", "IPFT per lot (₹)",
    "Stamp duty per lot (₹)", "GST per lot (₹)", "Total charges per lot (₹)",
    "Net P&L per lot after charges (₹)", "ATM CE premium return %",
    "Net return % after charges", "Entry bid-ask spread %",
    "Lots fillable at best ask (entry)", "Exit bid-ask spread %",
    "Lots fillable at best bid (exit)", "Stock price at entry (3:25 PM)",
    "Stock price at exit next day (10:00 AM)", "Next-day open vs prev close",
    "Passes momentum filter", "Passes lot size limit", "Expiry window clear",
    "Notes", "ATM PE strike", "ATM PE buy premium (3:25 PM)",
    "ATM PE sell premium (exit)", "ATM PE exit reason",
    "ATM PE P&L per lot (₹)", "ATM PE return %",
    "Near FUT expiry", "Near FUT entry (3:25 PM)", "Near FUT exit (10:00 AM)",
    "Near FUT P&L per lot (₹)", "Near FUT margin per lot (₹)",
    "Next FUT expiry", "Next FUT entry (3:25 PM)", "Next FUT exit (10:00 AM)",
    "Next FUT P&L per lot (₹)", "Next FUT margin per lot (₹)",
    "Far FUT expiry", "Far FUT entry (3:25 PM)", "Far FUT exit (10:00 AM)",
    "Far FUT P&L per lot (₹)", "Far FUT margin per lot (₹)",
    "Entry best bid, ATM CE (₹)", "Entry best-ask qty",
    "Entry ask qty, top 5 levels", "Entry best-bid qty",
    "Entry day volume (Groww)", "Entry open interest",
    "Exit best ask, ATM CE (₹)", "Exit best-bid qty",
    "Exit bid qty, top 5 levels", "Exit best-ask qty",
    "Exit day volume (Groww)", "Exit open interest",
]

# Added columns: identification, MACD values, stop-loss detail,
# exit outcomes and net results for the PE comparison.
EXTRA_COLUMNS = [
    "Trade key", "Strategy ID", "Stop-loss applied", "Universe priority",
    "Momentum rank", "Momentum reference date", "Momentum reference close",
    "Previous close (entry day)", "Selection time (3:20 PM)",
    "Entry quote time", "Entry-day close",
    "EMA 12", "EMA 26", "MACD", "MACD signal", "MACD histogram",
    "Previous MACD", "Previous signal", "Previous histogram",
    "Histogram change", "MACD above zero", "MACD above signal",
    "Strengthening momentum", "Fresh bullish crossover",
    "Bullish crossover above zero", "Strong bullish MACD",
    "ATM CE trading symbol", "ATM PE trading symbol",
    "Near FUT symbol", "Next FUT symbol", "Far FUT symbol", "FUT lot size",
    "Stop-loss level (₹)", "Stop-loss trigger time",
    "Stop-loss trigger LTP (₹)", "ATM CE opening bid (9:15 AM)",
    "ATM CE bid at 10:00 AM", "Exit quote time",
    "Outcome A: 9:15 exit net P&L per lot (₹)",
    "Outcome A: 9:15 exit net return %",
    "Outcome B: 10:00 exit, no SL, net P&L per lot (₹)",
    "Outcome B: 10:00 exit, no SL, net return %",
    "ATM CE max premium 9:15-10:00 (₹)", "ATM CE min premium 9:15-10:00 (₹)",
    "Max favourable excursion %", "Max adverse excursion %",
    "ATM PE total charges per lot (₹)", "ATM PE net P&L per lot (₹)",
    "ATM PE net return % after charges",
    trailing.COLUMN,
    TRAILING_STOP_APPLIED, "Strategy details",
    "15-minute signal time (IST)", "15-minute EMA20", "15-minute EMA50",
    "15-minute +DI (14)", "15-minute -DI (14)", "15-minute ADX (14)",
    "ADX change vs 3 bars prior", "Relative volume through 15:00",
    "Benchmark index", "Benchmark-relative return", "Pooled trend score", "Pooled rank",
    "Planned lots", "Paper quantity", "Two-sided lots fillable at entry",
    "Depth supports 1 lot(s)", "Depth supports 2 lot(s)", "Depth supports 3 lot(s)",
    "Liquidity decision", "Total paper charges (₹)", "Net paper P&L (₹)",
]
COLUMNS = SHEET_COLUMNS + EXTRA_COLUMNS

# Calculated as fractions (0.12); displayed as percentages in both logs.
PERCENT_COLUMNS = {
    "Day change at stock check", "30-day momentum %", "ATM CE premium return %",
    "Net return % after charges", "Entry bid-ask spread %",
    "Exit bid-ask spread %", "Next-day open vs prev close", "ATM PE return %",
    "ATM PE net return % after charges",
    "Outcome A: 9:15 exit net return %",
    "Outcome B: 10:00 exit, no SL, net return %",
    "Max favourable excursion %", "Max adverse excursion %",
    trailing.COLUMN, "Benchmark-relative return",
}


def percent_fraction(value):
    """Read either the original fractional value or a CSV percentage."""
    if isinstance(value, str) and value.strip().endswith("%"):
        return float(value.strip()[:-1]) / 100
    return float(value)


def csv_value(column, value):
    if column in PERCENT_COLUMNS and value not in (None, ""):
        return f"{percent_fraction(value):.2%}"
    return round(value, 4) if isinstance(value, float) else value


def read_log():
    if not LOG_FILE.exists():
        return []
    with LOG_FILE.open(newline="", encoding="utf-8") as handle:
        content = handle.read()
    return list(csv.DictReader(StringIO(content, newline="")))


def write_log(rows):
    """Write the whole log through a temporary file so a crash cannot
    leave it half written."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = LOG_FILE.with_suffix(".tmp")
    with open(temp, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS,
                                extrasaction="ignore")
        writer.writeheader()
        writer.writerows({k: csv_value(k, v)
                          for k, v in row.items()} for row in rows)
    replace_file(temp, LOG_FILE)
