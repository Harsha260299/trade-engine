"""CSV export for Closing Strength's SQLite audit."""
import json

import pandas as pd


def export_closing_strength(connection, directory):
    for table in ("trades", "runs", "audit"):
        frame = pd.read_sql_query(f"SELECT * FROM {table}", connection)
        if table == "trades" and not frame.empty:
            for field in ("details", "fees"):
                flat = pd.json_normalize([json.loads(value) if value else {} for value in frame[field]])
                frame = pd.concat([frame, flat.add_prefix(field + "_")], axis=1)
            frame["investment"] = frame.entry * frame.lot
        path = directory / f"{table}.csv"
        temp = path.with_suffix(".tmp")
        try:
            frame.to_csv(temp, index=False)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
