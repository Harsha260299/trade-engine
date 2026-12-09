"""Timing for the momentum and regime option portfolios."""
from datetime import date


STOP_LOSS = 0.10              # R2 and R5: exit if premium falls 10% from entry
ENTRY_QUOTES = "15:25:00"     # R1: entry quotes from 3:25 PM
ENTRY_HARD_STOP = "15:29:45"  # no entry quote after this
POOLED_QUOTE_AGE_SECONDS = 10
POOLED_SPREAD_CAP_PERCENT = 2.0
POOLED_PLANNED_LOTS = 1     # one to three lots per paper pick
EXIT_START = "09:15:00"       # stop-loss watch starts at the open
EXIT_TIME = "10:00:00"        # R1: time exit
EXIT_HARD_STOP = "10:10:00"   # delayed exit quotes allowed until this
POLL_SECONDS = 3              # gap between fallback REST checks
FEED_SILENCE = 10             # check REST after this many seconds without an LTP
MAX_BOOK_AGE = 5              # oldest streamed bid usable at an LTP trigger
EXIT_STATUS_SECONDS = 30
CASH_AUCTION_START = "15:15:00"
CASH_AUCTION_MATCHING = "15:30:00"
CASH_AUCTION_V2 = date(2026, 12, 7)  # NSE/CMTR/77754
BLOCK_EXPIRY_WINDOW = True    # R7: no entry on expiry day + next 3 trading days
EXPIRY_WINDOW_DAYS = 4


PREPARE_FROM = "08:00:00"     # prepare from this time on trading days
PREPARE_BEFORE_EXIT = "08:55:00"  # later than this, prepare after the exit
EXIT_FROM = "09:05:00"        # exit run starts (it waits for 9:15 itself)
ENTRY_FROM = "15:15:00"       # entry run starts (selects at 3:20, quotes 3:25)
PREPARE_UNTIL = ENTRY_FROM    # the entry jobs take priority when their window opens
