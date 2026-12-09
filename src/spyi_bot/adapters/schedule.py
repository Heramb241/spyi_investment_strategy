"""Market session schedule from Trading 212's working-schedule events.

Answers "is the regular session open at time t?" with True, False, or None (= unknown → fail closed).
SPYI has extendedHours = false, so only the regular session counts: open after OPEN or BREAK_END,
closed after anything else (CLOSE, BREAK_START, PRE_MARKET_OPEN, AFTER_HOURS_*, OVERNIGHT_OPEN,
or an event type we don't know).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

OPENING_EVENTS = frozenset({"OPEN", "BREAK_END"})
KNOWN_EVENTS = frozenset({
    "OPEN", "CLOSE", "BREAK_START", "BREAK_END",
    "PRE_MARKET_OPEN", "AFTER_HOURS_OPEN", "AFTER_HOURS_CLOSE", "OVERNIGHT_OPEN",
})

# If the most recent event is older than this, the schedule doesn't describe "now" reliably.
# Covers long weekends with holidays (e.g. Easter: Thursday close → Tuesday open).
MAX_GAP = timedelta(days=6)


@dataclass(frozen=True)
class MarketEvent:
    at: datetime     # aware UTC
    type: str


@dataclass(frozen=True)
class MarketSchedule:
    exchange: str
    schedule_id: int
    events: tuple[MarketEvent, ...]   # sorted by time
    fetched_at: datetime

    def is_open(self, at: datetime) -> bool | None:
        if at.tzinfo is None:
            raise ValueError("is_open needs an aware datetime")
        previous = None
        following = None
        for ev in self.events:
            if ev.at <= at:
                previous = ev
            else:
                following = ev
                break
        if previous is None or following is None:
            return None                      # outside the data we have
        if at - previous.at > MAX_GAP:
            return None
        if previous.type not in KNOWN_EVENTS:
            return False                     # unknown event: treat as closed
        return previous.type in OPENING_EVENTS

    def session_start(self, at: datetime) -> datetime | None:
        """Start of the open session containing `at` (latest OPEN/BREAK_END), or None if not open."""
        if self.is_open(at) is not True:
            return None
        start = None
        for ev in self.events:
            if ev.at > at:
                break
            if ev.type in OPENING_EVENTS:
                start = ev.at
        return start

    def unknown_event_types(self) -> set[str]:
        return {e.type for e in self.events} - KNOWN_EVENTS

    def next_open(self, after: datetime) -> datetime | None:
        for ev in self.events:
            if ev.at > after and ev.type == "OPEN":
                return ev.at
        return None
