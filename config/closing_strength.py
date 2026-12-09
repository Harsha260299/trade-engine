"""Closing Strength's audited inputs, output and rule version."""
from config.settings import BASE, OUT_DIR, UNIVERSE_DIR

# Discover existing standalone inputs/state without moving the ledger.
legacy_data = BASE.parent / "data"
legacy_state = BASE.parent / "state"
DATA = BASE / "config" / "closing_strength"
if not DATA.exists() and legacy_data.exists():
    DATA = legacy_data
STATE = legacy_state if (legacy_state / "paper.sqlite").exists() else OUT_DIR / "closing_strength"
CACHE = STATE / "history"
NIFTY50 = DATA / "nifty50.csv" if (DATA / "nifty50.csv").exists() else UNIVERSE_DIR / "nifty50.csv"

VERSION = "closing-strength-v1.3"
LOT_CAP = 10_000
PREPARE_FROM = (8, 0)
PREPARE_PAUSE = (9, 0)
PREPARE_RESUME = (10, 11)
PREPARE_END = (15, 5)
AFTERNOON_FROM = (15, 5)
AFTERNOON_DEADLINE = (15, 8)
MORNING_FROM = (9, 15)
EXIT_GRACE = (10, 10)
