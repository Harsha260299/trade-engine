"""Transactional trade state shared by the Closing Strength schedule and CLI."""
import json

from config.closing_strength import STATE, VERSION
from market_data.clock import now
from risk.profiles import VARIANTS
from storage.csv_export import export_closing_strength
from storage.database import open_database


class ClosingTradeRepository:
    def __init__(self, directory=STATE):
        self.directory = directory

    def __enter__(self):
        self.db = open_database(self.directory)
        return self

    def __exit__(self, *_):
        self.db.close()

    def has_unclosed(self):
        return self.db.execute("SELECT 1 FROM trades WHERE status != 'CLOSED' LIMIT 1").fetchone() is not None

    def due(self, day):
        return self.db.execute("SELECT * FROM trades WHERE status='OPEN' AND exit_date=?",
                               (str(day),)).fetchall()

    def has_due(self, day):
        return self.db.execute("SELECT 1 FROM trades WHERE status='OPEN' AND exit_date<=? LIMIT 1",
                               (str(day),)).fetchone() is not None

    def can_start(self, day):
        return self.db.execute(
            """SELECT 1 FROM runs WHERE day=? AND status IN ('COMPLETE', 'NO_TRADE')
               UNION ALL SELECT 1 FROM trades WHERE entry_date=? LIMIT 1""",
            (str(day), str(day)),
        ).fetchone() is None

    def start(self, day):
        if not self.can_start(day):
            raise ValueError("Closing Strength already recorded entries or finished this session")
        with self.db:
            self.db.execute(
                """INSERT INTO runs VALUES (?, ?, 'STARTED', ?)
                   ON CONFLICT(day) DO UPDATE SET started=excluded.started, status=excluded.status,
                   detail=excluded.detail""",
                (str(day), now().isoformat(), VERSION),
            )

    def finish(self, day, status, detail):
        with self.db:
            self.db.execute("UPDATE runs SET status=?, detail=? WHERE day=?", (status, detail, str(day)))

    def record_missed(self, day):
        with self.db:
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO runs VALUES (?, ?, 'MISSED', ?)""",
                (str(day), now().isoformat(), "Closing Strength afternoon start window missed"),
            )
        return cursor.rowcount > 0

    def audit(self, day, symbol, stage, payload):
        with self.db:
            self.db.execute("INSERT INTO audit(day,symbol,stage,payload) VALUES(?,?,?,?)",
                            (str(day), symbol, stage, json.dumps(payload, default=str)))

    def record_selection(self, day, picks):
        with self.db:
            self.db.executemany("INSERT INTO audit(day,symbol,stage,payload) VALUES(?,?,'SELECTED',?)",
                                [(str(day), pick["symbol"], json.dumps(pick, default=str)) for pick in picks])

    def enter(self, day, exit_day, pick, stamp, ask):
        details = json.dumps(pick)
        with self.db:
            self.db.executemany(
                """INSERT INTO trades
                   (entry_date,strategy,symbol,contract,expiry,strike,lot,entry_ts,entry,exit_date,status,details)
                   VALUES (?,?,?,?,?,?,?,?,?,?,'OPEN',?)""",
                [(str(day), variant, pick["symbol"], pick["contract"], pick["expiry"], pick["strike"],
                  pick["lot"], stamp.isoformat(), ask, str(exit_day), details) for variant in VARIANTS],
            )

    def validate_open_strategies(self):
        placeholders = ",".join("?" for _ in VARIANTS)
        row = self.db.execute(
            f"SELECT 1 FROM trades WHERE status='OPEN' AND strategy NOT IN ({placeholders}) LIMIT 1",
            VARIANTS,
        ).fetchone()
        if row:
            raise ValueError("Reconcile open Closing Strength trades from older rule versions first")

    def mark_unfilled(self, day, *, stale=False):
        relation = "<" if stale else "="
        reason = "MISSED_EXIT_SESSION" if stale else "NO_EXECUTABLE_EXIT_BY_DEADLINE"
        with self.db:
            self.db.execute(
                f"UPDATE trades SET status='UNRESOLVED', reason=? WHERE status='OPEN' AND exit_date {relation} ?",
                (reason, str(day)),
            )

    def observe(self, row, details):
        with self.db:
            self.db.execute(
                """UPDATE trades SET details=? WHERE entry_date=? AND strategy=? AND symbol=? AND status='OPEN'""",
                (json.dumps(details), row["entry_date"], row["strategy"], row["symbol"]),
            )

    def close_trade(self, row, details, fees, stamp, bid, reason):
        with self.db:
            self.db.execute(
                """UPDATE trades SET status='CLOSED', exit_ts=?, exit=?, reason=?, fees=?, details=?
                   WHERE entry_date=? AND strategy=? AND symbol=? AND status='OPEN'""",
                (stamp.isoformat(), bid, reason, json.dumps(fees), json.dumps(details),
                 row["entry_date"], row["strategy"], row["symbol"]),
            )

    def export(self):
        export_closing_strength(self.db, self.directory)
