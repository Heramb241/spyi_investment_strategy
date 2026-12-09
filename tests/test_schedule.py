from datetime import datetime, timezone

import pytest

from spyi_bot.adapters.schedule import MarketEvent, MarketSchedule


def t(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def schedule(*events):
    return MarketSchedule("Xetra", 166, tuple(MarketEvent(at, typ) for at, typ in events), t(9, 7))


XETRA = schedule(
    (t(9, 8), "OPEN"), (t(9, 16, 30), "CLOSE"),
    (t(10, 8), "OPEN"), (t(10, 11), "BREAK_START"), (t(10, 11, 5), "BREAK_END"), (t(10, 16, 30), "CLOSE"),
    (t(11, 8), "OPEN"), (t(11, 16, 30), "CLOSE"),
)


@pytest.mark.parametrize(("at", "expected"), [
    (t(9, 8), True),               # exactly at open
    (t(9, 12), True),
    (t(9, 16, 30), False),         # exactly at close
    (t(9, 20), False),             # evening
    (t(10, 11, 2), False),         # during break
    (t(10, 11, 5), True),          # break over
    (t(9, 7), None),               # before first known event
    (t(11, 17), None),             # after last known event: no future data
])
def test_is_open(at, expected):
    assert XETRA.is_open(at) is expected


def test_unknown_event_type_is_closed():
    s = schedule((t(9, 8), "OPEN"), (t(9, 12), "SOMETHING_NEW"), (t(9, 16), "CLOSE"))
    assert s.is_open(t(9, 13)) is False
    assert s.unknown_event_types() == {"SOMETHING_NEW"}


def test_extended_hours_events_do_not_count_as_open():
    s = schedule((t(9, 16, 30), "CLOSE"), (t(9, 17), "AFTER_HOURS_OPEN"), (t(9, 20), "AFTER_HOURS_CLOSE"),
                 (t(10, 8), "OPEN"))
    assert s.is_open(t(9, 18)) is False


def test_long_gap_is_unknown():
    s = schedule((t(1, 8), "OPEN"), (t(9, 8), "CLOSE"))
    assert s.is_open(t(8, 8)) is None


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        XETRA.is_open(datetime(2026, 12, 9, 12))


def test_next_open():
    assert XETRA.next_open(t(9, 17)) == t(10, 8)
    assert XETRA.next_open(t(11, 9)) is None
