"""Point-in-time cash-equity split ledger."""
import json
import math
from dataclasses import dataclass
from datetime import date

from market_data.candle_manager import Candle, DataUnavailable


@dataclass(frozen=True)
class SplitLedger:
    coverage_start: date
    coverage_end: date
    symbols: frozenset
    factors: dict

    @classmethod
    def read(cls, path):
        payload = json.loads(path.read_text(encoding="utf-8"))
        start = date.fromisoformat(payload["coverage_start"])
        end = date.fromisoformat(payload["coverage_end"])
        if start > end:
            raise ValueError("Invalid split ledger coverage dates")
        symbols = frozenset(name.strip().upper() for name in payload["symbols"])
        factors = {}
        for event in payload["splits"]:
            symbol = event["symbol"].strip().upper()
            day = date.fromisoformat(event["ex_date"])
            factor = float(event["price_factor"])
            if (not start <= day <= end or not math.isfinite(factor) or factor <= 0
                    or (symbol, day) in factors or (symbol not in symbols and "*" not in symbols)):
                raise ValueError(f"Invalid or duplicate split for {symbol} on {day}")
            factors[symbol, day] = factor
        return cls(start, end, symbols, factors)

    def check(self, symbol, start, end):
        if (start < self.coverage_start or end > self.coverage_end
                or (symbol not in self.symbols and "*" not in self.symbols)):
            raise DataUnavailable("split ledger does not cover this symbol and date range")

    def adjust(self, symbol, bars, through):
        self.check(symbol, bars[0].timestamp.date(), through)
        events = [(ex_date, factor) for (name, ex_date), factor in self.factors.items()
                  if name == symbol and ex_date <= through]
        if not events:
            return bars
        adjusted = []
        for bar in bars:
            factor = math.prod(factor for ex_date, factor in events if bar.timestamp.date() < ex_date)
            adjusted.append(Candle(bar.timestamp, bar.open * factor, bar.high * factor,
                                   bar.low * factor, bar.close * factor, bar.volume / factor))
        return adjusted
