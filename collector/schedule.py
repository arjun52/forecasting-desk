"""Decide what a tick should do. Pure functions: no clock, disk or network."""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Event:
    series: str
    ticker: str
    close_times: tuple[datetime, ...]


@dataclass(frozen=True)
class Due:
    kind: str                       # "full", "burst" or "nothing"
    events: tuple[Event, ...] = ()  # for a burst


def slot_start(moment: datetime, minutes: int) -> datetime:
    """The start of the UTC slot that contains moment."""
    return moment.replace(minute=moment.minute - moment.minute % minutes,
                          second=0, microsecond=0)


def in_burst(now: datetime, close: datetime, before_minutes: int, after_minutes: int) -> bool:
    # Compare whole minutes, so a tick that starts a second late still counts.
    minute = slot_start(now, 1)
    return (close - timedelta(minutes=before_minutes) <= minute
            <= close + timedelta(minutes=after_minutes))


def decide(now: datetime, slot_done: bool, events: tuple[Event, ...],
           before_minutes: int, after_minutes: int) -> Due:
    if not slot_done:
        return Due("full")
    closing = tuple(event for event in events
                    if any(in_burst(now, close, before_minutes, after_minutes)
                           for close in event.close_times))
    return Due("burst", closing) if closing else Due("nothing")
