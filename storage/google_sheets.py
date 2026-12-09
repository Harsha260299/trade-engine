"""Sync paper trading records and status to the configured Google spreadsheet."""
import os
from datetime import timedelta

from config.settings import BASE
from market_data.clock import log, now
from storage.trade_repository import COLUMNS, PERCENT_COLUMNS, percent_fraction, read_log

SHEET_TAB = "Local Log"
STATUS_TABS = {
    "options": "Minute Status",
    "closing-strength": "Minute Status - Closing Strength",
    "cash-equity": "Minute Status - Cash Equity",
}


def sheet_id():
    from dotenv import load_dotenv

    load_dotenv(BASE / ".env")
    return os.environ.get("SHEET_ID")


def open_sheet(key, *, timeout=None):
    import gspread

    client = gspread.service_account(filename=str(BASE / "service_account.json"))
    if timeout is not None:
        client.set_timeout(timeout)
    return client.open_by_key(key)


class StatusSheet:
    def __init__(self, key):
        self.key = key
        self.sheet = None
        self.tabs = {}

    def update(self, stamp, status):
        import gspread

        if self.sheet is None:
            self.sheet = open_sheet(self.key, timeout=8)
        title = STATUS_TABS[status.group]
        rows = status.sheet_rows(stamp)
        width = len(rows[3])
        if title not in self.tabs:
            try:
                tab = self.sheet.worksheet(title)
            except gspread.WorksheetNotFound:
                try:
                    tab = self.sheet.add_worksheet(title, rows=max(100, len(rows)), cols=width)
                except gspread.APIError as error:
                    # Another status publisher may have created the tab since the lookup.
                    try:
                        tab = self.sheet.worksheet(title)
                    except gspread.WorksheetNotFound:
                        raise error from None
            self.tabs[title] = tab, len(tab.get("A:A"))
        tab, previous = self.tabs[title]
        values = [row + [""] * (width - len(row)) for row in rows]
        values.extend([[""] * width for _ in range(previous - len(values))])
        try:
            if len(values) > tab.row_count or width > tab.col_count:
                tab.resize(rows=max(len(values), tab.row_count), cols=max(width, tab.col_count))
            tab.update(range_name="A1", values=values, raw=True)
        except gspread.APIError:
            del self.tabs[title]
            raise
        self.tabs[title] = tab, len(rows)


def sync():
    """Copy the options trade log to Local Log, matching columns by header name."""
    import gspread
    from gspread.utils import rowcol_to_a1

    sheet_id()
    sheet = open_sheet(os.environ["SHEET_ID"])
    try:
        tab = sheet.worksheet(SHEET_TAB)
    except gspread.WorksheetNotFound:
        tab = sheet.add_worksheet(SHEET_TAB, rows=1000, cols=len(COLUMNS))

    values = tab.get_all_values()
    header = values[0] if values else []
    header += [c for c in COLUMNS if c not in header]
    if tab.col_count < len(header):
        tab.add_cols(len(header) - tab.col_count)
    tab.update(range_name="A1", values=[header])
    key = header.index("Trade key")
    exit_reason = header.index("ATM CE exit reason")
    existing = {row[key]: (n, row) for n, row in enumerate(values[1:], 2)
                if len(row) > key and row[key]}

    def show(column, value):
        if value in (None, ""):
            return ""
        if column in PERCENT_COLUMNS:
            return percent_fraction(value)
        return value

    recent = str(now().date() - timedelta(days=7))
    updates, appends = [], []
    for row in read_log():
        if row["Trade key"] in existing:
            n, old = existing[row["Trade key"]]
            old = old + [""] * (len(header) - len(old))
            if (row["Entry date"] < recent and old[exit_reason]
                    and old[exit_reason] == row["ATM CE exit reason"]):
                continue
            # Columns the sheet has but the log does not are left untouched.
            line = [show(c, row[c]) if c in row else old[i]
                    for i, c in enumerate(header)]
            updates.append({"range": f"A{n}", "values": [line]})
        else:
            appends.append([show(c, row.get(c)) for c in header])
    if updates:
        tab.batch_update(updates, value_input_option="USER_ENTERED")
    if appends:
        tab.append_rows(appends, value_input_option="USER_ENTERED")
    percent_format = {"numberFormat": {"type": "PERCENT", "pattern": "0.00%"}}
    tab.batch_format([
        {"range": f"{rowcol_to_a1(2, i)[:-1]}2:{rowcol_to_a1(2, i)[:-1]}",
         "format": percent_format}
        for i, column in enumerate(header, 1) if column in PERCENT_COLUMNS
    ])
    log(f"Google Sheets sync completed for Local Log ({len(appends)} rows added, {len(updates)} updated)")
