"""Read configured NSE universe lists."""
import csv

from config.settings import N100, UNIVERSE_DIR, UNIVERSES
from market_data.candle_manager import DataUnavailable
from market_data.clock import log


def load_universe(universes=(*UNIVERSES, (N100, "nifty100.csv"))):
    """Return {symbol: [universe names in priority order]}."""
    members = {}
    for name, filename in universes:
        path = UNIVERSE_DIR / filename
        with open(path, newline="", encoding="utf-8-sig") as handle:
            symbols = dict.fromkeys(row["Symbol"].strip().upper() for row in csv.DictReader(handle))
        symbols.pop("", None)
        if not symbols:
            raise SystemExit(f"{filename} is empty")
        log(f"{name}: {len(symbols)} symbols")
        for symbol in symbols:
            members.setdefault(symbol, []).append(name)
    return members


def load_cash_universe(cfg):
    members = {}
    for name, filename in cfg.universes:
        with (UNIVERSE_DIR / filename).open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if "Symbol" not in (reader.fieldnames or []):
                raise ValueError(f"{filename} needs a Symbol column")
            for row in reader:
                symbol = row["Symbol"].strip().upper()
                if not symbol:
                    continue
                company = (row.get("Company Name") or "").strip()
                stock = members.setdefault(symbol, {"stock_name": symbol, "universes": []})
                if company and stock["stock_name"] == symbol:
                    stock["stock_name"] = company
                if name not in stock["universes"]:
                    stock["universes"].append(name)
    if not members:
        raise ValueError("The cash-equity universe is empty")
    return members
