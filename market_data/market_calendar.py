"""Shared NSE session dates and the verified Closing Strength calendar."""
import json
from datetime import date, datetime, timedelta

from config.options import EXPIRY_WINDOW_DAYS
from config.settings import HOLIDAY_FILE, IST

HOLIDAYS = {date.fromisoformat(line).isoformat()
            for raw in HOLIDAY_FILE.read_text(encoding="utf-8").splitlines()
            if (line := raw.split("#", 1)[0].strip())}


def at(day, clock):
    return datetime.combine(day, clock, IST)


def is_session(day):
    return day.weekday() < 5 and day.isoformat() not in HOLIDAYS


def next_session(day):
    day += timedelta(days=1)
    while not is_session(day):
        day += timedelta(days=1)
    return day


def prior_sessions(day, count):
    sessions = []
    while len(sessions) < count:
        day -= timedelta(days=1)
        if is_session(day):
            sessions.append(day)
    return sessions[::-1]


def monthly_expiry(year, month):
    """NSE stock F&O monthly expiry: last Tuesday, earlier if a holiday."""
    day = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
    while day.weekday() != 1:
        day -= timedelta(days=1)
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def expiry_window_clear(today, window_days=EXPIRY_WINDOW_DAYS):
    """R7: False on expiry day and the next 3 trading days."""
    for back in (0, 1):
        month = today.month - back
        year = today.year if month > 0 else today.year - 1
        expiry = monthly_expiry(year, month if month > 0 else 12)
        if expiry > today:
            continue
        days, day = 1, expiry
        while day < today:
            day = next_session(day)
            days += 1
        if days <= window_days:
            return False, expiry
    return True, None


class VerifiedCalendar:
    def __init__(self, path):
        obj = json.loads(path.read_text(encoding="utf-8"))
        self.start = date.fromisoformat(obj["start"])
        self.end = date.fromisoformat(obj["through"])
        self.holidays = {date.fromisoformat(day) for day in obj["holidays"]}
        if obj.get("verified") is not True or self.start > self.end:
            raise ValueError("Verify NSE holiday calendar first")

    def is_session(self, day):
        if not self.start <= day <= self.end:
            raise ValueError(f"Calendar missing coverage for {day}")
        return day.weekday() < 5 and day not in self.holidays

    def next(self, day):
        day += timedelta(days=1)
        while not self.is_session(day):
            day += timedelta(days=1)
        return day

    def previous(self, day, count):
        dates = []
        while len(dates) < count:
            day -= timedelta(days=1)
            if self.is_session(day):
                dates.append(day)
        return sorted(dates)

    def reduced(self, day):
        next_day = self.next(day)
        return day.weekday() == 4 or any(day + timedelta(days=i) in self.holidays
                                        for i in range(1, (next_day - day).days))
