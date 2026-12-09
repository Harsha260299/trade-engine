"""SQLite connection for the original Closing Strength ledger format."""
import sqlite3

from config.closing_strength import STATE

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(day TEXT PRIMARY KEY, started TEXT, status TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, day TEXT, symbol TEXT, stage TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS trades(
    entry_date TEXT, strategy TEXT, symbol TEXT, contract TEXT, expiry TEXT,
    strike REAL, lot INTEGER, entry_ts TEXT, entry REAL, exit_date TEXT, status TEXT,
    exit_ts TEXT, exit REAL, reason TEXT, details TEXT, fees TEXT,
    PRIMARY KEY(entry_date, strategy, symbol)
);
"""


def open_database(directory=STATE):
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "paper.sqlite", timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA)
    except BaseException:
        connection.close()
        raise
    return connection
