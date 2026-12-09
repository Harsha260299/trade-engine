"""Shared project paths and index settings."""
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
BASE = Path(__file__).resolve().parents[1]
UNIVERSE_DIR = BASE / "universe"
OUT_DIR = BASE / "output"
TOKEN_FILE = BASE / ".token.json"
HOLIDAY_FILE = BASE / "config" / "market_holidays.txt"

UNIVERSES = [
    ("NIFTY 50", "nifty50.csv"),
    ("NIFTY BANK", "niftybank.csv"),
    ("NIFTY MIDCAP 150", "niftymidcap150.csv"),
]
CORE = [name for name, _ in UNIVERSES]
N100 = "NIFTY 100"
