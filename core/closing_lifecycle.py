"""Schedule Closing Strength preparation, entry and next-session exit."""
from datetime import timedelta

from config.closing_strength import (
    AFTERNOON_DEADLINE, AFTERNOON_FROM, DATA, MORNING_FROM, PREPARE_END, PREPARE_FROM,
    PREPARE_PAUSE, PREPARE_RESUME, STATE,
)
from execution.closing_strength_execution import morning
from market_data.clock import log, now
from market_data.closing_strength_data import ClosingData, at, prepare
from market_data.market_calendar import VerifiedCalendar
from storage.closing_trade_repository import ClosingTradeRepository
from strategies.closing_strength.strategy import afternoon


class ClosingLifecycle:
    def __init__(self, client):
        self.data = ClosingData(client)
        self.prepared_day = None
        self.next_prepare = None
        self.afternoon_day = None
        self.last_issue = None

    def tick(self):
        stamp = now()
        day = stamp.date()
        try:
            calendar = VerifiedCalendar(DATA / "calendar.json")
            if not calendar.is_session(day):
                return 60
        except (OSError, ValueError, KeyError, TypeError) as error:
            issue = str(error)
            if issue != self.last_issue:
                log(f"Closing Strength waiting for a verified calendar. {issue}")
                self.last_issue = issue
            return 30

        if stamp >= at(day, *MORNING_FROM) and (STATE / "paper.sqlite").exists():
            with ClosingTradeRepository() as repository:
                if repository.has_due(day):
                    morning(self.data, day, calendar, repository, resume=True)
                    return 1

        if at(day, *AFTERNOON_FROM) <= stamp < at(day, *AFTERNOON_DEADLINE) and self.afternoon_day != day:
            with ClosingTradeRepository() as repository:
                if repository.can_start(day):
                    afternoon(self.data, day, calendar, repository)
            self.afternoon_day = day
            return 1
        if stamp >= at(day, *AFTERNOON_DEADLINE) and self.afternoon_day != day:
            with ClosingTradeRepository() as repository:
                if repository.record_missed(day):
                    repository.export()
                    log(f"{day}: Closing Strength afternoon start window missed")
            self.afternoon_day = day

        prep_deadline = at(day, *PREPARE_PAUSE) if stamp < at(day, *PREPARE_PAUSE) else at(day, *PREPARE_END)
        prep_open = at(day, *PREPARE_FROM) <= stamp < at(day, *PREPARE_PAUSE) or (
            at(day, *PREPARE_RESUME) <= stamp < prep_deadline)
        if prep_open and self.prepared_day != day and (self.next_prepare is None or stamp >= self.next_prepare):
            self.next_prepare = stamp + timedelta(minutes=10)
            if prepare(self.data, day, calendar, deadline=prep_deadline):
                self.prepared_day = day
        return 1 if at(day, 15, 4) <= stamp < at(day, *AFTERNOON_DEADLINE) else 5
