from datetime import datetime, timedelta, timezone

import pytest

from collector.schedule import Event, decide, slot_start

CLOSE = datetime(2030, 1, 3, 13, 29, tzinfo=timezone.utc)
EVENT = Event("KXAAA", "KXAAA-30JAN03", (CLOSE,))


def at(text):
    return datetime.fromisoformat(f"2030-01-03T{text}+00:00")


@pytest.mark.parametrize("now, slot", [
    ("12:00:00", "12:00:00"), ("12:14:59.999", "12:00:00"), ("12:15:00", "12:15:00"),
    ("12:59:59", "12:45:00"), ("00:00:01", "00:00:00")])
def test_slot_boundaries(now, slot):
    assert slot_start(at(now), 15) == at(slot)


@pytest.mark.parametrize("now, kind", [
    ("12:58:59.9", "nothing"), ("12:59:00", "burst"), ("13:29:00", "burst"),
    ("13:34:02", "burst"),      # a tick that starts late in its minute still counts
    ("13:35:00", "nothing")])
def test_burst_window_edges(now, kind):
    assert decide(at(now), True, (EVENT,), 30, 5).kind == kind


def test_full_pass_comes_before_a_burst():
    due = decide(at("13:15:00"), False, (EVENT,), 30, 5)
    assert due.kind == "full" and due.events == ()


def test_only_closing_events_are_in_the_burst():
    later = Event("KXBBB", "KXBBB-1", (CLOSE + timedelta(hours=3),))
    mixed = Event("KXCCC", "KXCCC-1", (CLOSE - timedelta(days=1), CLOSE))
    unknown = Event("KXDDD", "KXDDD-1", ())
    assert decide(at("13:20:00"), True, (later, EVENT, mixed, unknown), 30, 5).events == (EVENT, mixed)
