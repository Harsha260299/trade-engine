"""Publish a minute snapshot on independent terminal and Sheets workers."""
from config.settings import BASE
from market_data.clock import now
from reporting.minute_status import collect, show
from storage.google_sheets import StatusSheet, sheet_id


class MinuteStatus:
    def __init__(self, groups, options=None):
        self.groups = groups
        self.options = options
        key = sheet_id()
        self.sheet = StatusSheet(key) if key and (BASE / "service_account.json").is_file() else None
        self.sheet_message = "Waiting for first update" if self.sheet else "Not configured"
        self.latest = None
        self.last_attempt = None
        self.terminal_status = {}

    def snapshot(self):
        stamp = now()
        activity = self.options.memo.activity if self.options is not None else None
        return stamp, collect(stamp, self.groups, activity)

    def tick(self):
        stamp, statuses = self.snapshot()
        # Options already report their opening inventory, fills and exits from the lifecycle.
        changed = [status for status in statuses if status.group != "options"
                   and status != self.terminal_status.get(status.group)]
        if changed:
            show(stamp, changed, self.sheet_message)
            self.terminal_status.update((status.group, status) for status in changed)
        self.latest = stamp, statuses
        current = now()
        return 60 - current.second - current.microsecond / 1_000_000

    def sync_tick(self):
        snapshot = self.latest
        if snapshot is not None and snapshot[0] != self.last_attempt:
            self.last_attempt = snapshot[0]
            self.publish(*snapshot)
        return 1

    def publish(self, stamp, statuses):
        if self.sheet is None:
            return False
        errors = []
        for status in statuses:
            if not status.available:
                errors.append(f"{status.group}: local status unavailable")
                continue
            try:
                self.sheet.update(stamp, status)
            except Exception as error:
                response = getattr(error, "response", None)
                http = getattr(response, "status_code", None)
                reason = f"HTTP {http}" if http is not None else type(error).__name__
                errors.append(f"{status.group}: {reason}")
        self.sheet_message = ("Update failed (" + ", ".join(errors) + ")" if errors
                              else f"Updated {now():%H:%M:%S} IST")
        return not errors
