"""Today's trading session from the Trading 212 exchange schedule, for `--session` (D50).

Pure: schedule + time in, plan out. The bot run by Task Scheduler uses it to decide whether to run
today and when to exit (close + configured minutes). Holidays, half-days and DST come from the
schedule itself, not from a hard-coded clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from spyi_bot.adapters.schedule import OPENING_EVENTS, MarketSchedule

Kind = Literal["no_session_today", "before_open", "open", "after_close", "unknown"]


@dataclass(frozen=True)
class SessionPlan:
    kind: Kind
    detail: str
    open_at: datetime | None = None
    close_at: datetime | None = None
    exit_at: datetime | None = None     # when the bot should stop (close + linger)
    next_open: datetime | None = None   # first OPEN after today's session (or after now)

    @property
    def should_run(self) -> bool:
        return self.kind in ("before_open", "open")


def plan_session(schedule: MarketSchedule, now: datetime, tz: ZoneInfo, linger: timedelta) -> SessionPlan:
    if now.tzinfo is None:
        raise ValueError("plan_session needs an aware datetime")
    today = now.astimezone(tz).date()
    todays = [e for e in schedule.events if e.at.astimezone(tz).date() == today]
    opens = [e.at for e in todays if e.type == "OPEN"]
    if not schedule.events or schedule.events[-1].at <= now:
        return SessionPlan("unknown", "schedule has no events after now")
    if not opens:
        if schedule.events[0].at.astimezone(tz).date() > today:
            return SessionPlan("unknown", "schedule starts after today")
        nxt = schedule.next_open(now)
        return SessionPlan("no_session_today", "no trading session today", next_open=nxt)
    open_at = opens[0]
    closes = [e.at for e in todays if e.at > open_at and e.type not in OPENING_EVENTS]
    if not closes:
        return SessionPlan("unknown", "today's session has no closing event in the schedule", open_at=open_at)
    close_at = closes[-1]
    exit_at = close_at + linger
    nxt = schedule.next_open(close_at)
    if now < open_at:
        kind: Kind = "before_open"
    elif now < exit_at:
        kind = "open"
    else:
        kind = "after_close"
    return SessionPlan(kind, f"session {open_at.astimezone(tz):%H:%M}–{close_at.astimezone(tz):%H:%M}",
                       open_at, close_at, exit_at, nxt)


def describe_next_open(plan: SessionPlan, tz: ZoneInfo) -> str:
    return f"{plan.next_open.astimezone(tz):%a %d %b %H:%M}" if plan.next_open else "unknown"
