import logging
from collections import defaultdict
from datetime import (
    date,
    datetime,
    time,
    timedelta,
    timezone,
)
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
from aw_core import Event

logger = logging.getLogger(__name__)


def split_event_on_time(event: Event, timestamp: datetime) -> Tuple[Event, Event]:
    event1 = Event(**event)
    event2 = Event(**event)
    assert timestamp > event.timestamp
    event1.duration = timestamp - event1.timestamp
    event2.duration = (event2.timestamp + event2.duration) - timestamp
    event2.timestamp = timestamp
    assert event1.timestamp < event2.timestamp
    assert event.duration == event1.duration + event2.duration
    return event1, event2


def next_hour(timestamp: datetime) -> datetime:
    return datetime.combine(timestamp.date(), time(timestamp.hour)).replace(
        tzinfo=timestamp.tzinfo
    ) + timedelta(hours=1)


def test_next_hour() -> None:
    assert next_hour(datetime(2019, 1, 1, 6, 23)) == datetime(2019, 1, 1, 7)
    assert next_hour(datetime(2019, 1, 1, 23, 23)) == datetime(2019, 1, 2, 0)


def split_event_on_hour(event: Event) -> List[Event]:
    hours_crossed = (event.timestamp + event.duration).hour - event.timestamp.hour
    if hours_crossed == 0:
        return [event]
    else:
        _next_hour = next_hour(event.timestamp)
        event1, event_n = split_event_on_time(event, _next_hour)
        return [event1, *split_event_on_hour(event_n)]


def test_split_event_on_hour() -> None:
    e = Event(
        timestamp=datetime(2019, 1, 1, 11, 30, tzinfo=timezone.utc),
        duration=timedelta(minutes=1),
    )
    assert len(split_event_on_hour(e)) == 1

    e = Event(
        timestamp=datetime(2019, 1, 1, 11, 30, tzinfo=timezone.utc),
        duration=timedelta(hours=2),
    )
    split_events = split_event_on_hour(e)
    assert len(split_events) == 3


def start_of_day(dt: datetime) -> datetime:
    today = dt.date()
    return datetime(today.year, today.month, today.day, tzinfo=timezone.utc)


def end_of_day(dt: datetime) -> datetime:
    return start_of_day(dt) + timedelta(days=1)


def get_week_start(dt: datetime) -> datetime:
    start = dt - timedelta(days=dt.date().weekday())
    return datetime.combine(start.date(), time(), tzinfo=dt.tzinfo)


def is_in_same_week(dt1: datetime, dt2: datetime) -> bool:
    return get_week_start(dt1) == get_week_start(dt2)


def split_into_weeks(start: datetime, end: datetime) -> List[Tuple[datetime, datetime]]:
    if start == end:
        return []
    elif is_in_same_week(start, end):
        return [(start, end)]
    else:
        split = get_week_start(start) + timedelta(days=7)
        return [(start, split)] + split_into_weeks(split, end)


def test_split_into_weeks() -> None:
    # tznaive
    split = split_into_weeks(
        datetime(2019, 1, 3, 12),
        datetime(2019, 1, 18, 0, 2),
    )
    for dtstart, dtend in split:
        print(dtstart, dtend)
    assert len(split) == 3

    # tzaware
    split = split_into_weeks(
        datetime(2019, 1, 3, 12, tzinfo=timezone.utc),
        datetime(2019, 1, 18, 0, 2, tzinfo=timezone.utc),
    )
    for dtstart, dtend in split:
        print(dtstart, dtend)
    assert len(split) == 3


def split_into_days(start: datetime, end: datetime) -> List[Tuple[datetime, datetime]]:
    if start == end:
        return []
    elif start.date() == end.date():
        return [(start, end)]
    else:
        split = datetime.combine(start.date(), time()) + timedelta(days=1)
        return [(start, split)] + split_into_days(split, end)


def test_split_into_days() -> None:
    split = split_into_days(datetime(2019, 1, 3, 12), datetime(2019, 1, 6, 0, 2))
    for dtstart, dtend in split:
        print(dtstart, dtend)
    assert len(split) == 4


def verify_no_overlap(events: List[Event]) -> None:
    events = sorted(events, key=lambda e: e.timestamp)
    try:
        assert all(
            [
                e1.timestamp + e1.duration <= e2.timestamp
                for e1, e2 in zip(events[:-1], events[1:])
            ]
        )
    except AssertionError:
        n_overlaps, total_overlap = compute_total_overlap(events)
        print(
            f"[WARNING] Found {n_overlaps} events overlapping, totalling: {total_overlap}"
        )


def compute_total_overlap(events: List[Event]) -> Tuple[int, timedelta]:
    events = sorted(events, key=lambda e: e.timestamp)
    n_overlaps = 0
    total_overlap = timedelta()
    i, j = 0, 1
    assert len(events) > 1
    while j < len(events):
        e1, e2 = events[i], events[j]
        if e1.timestamp + e1.duration > e2.timestamp:
            n_overlaps += 1
            overlap_start = max(e1.timestamp, e2.timestamp)
            overlap_end = min(e1.timestamp + e1.duration, e2.timestamp + e2.duration)
            total_overlap += overlap_end - overlap_start
            j += 1
            logger.debug("j+")
        else:
            if j - i > 1:
                # if j isn't directly ahead of i, we can skip ahead
                i += 1
                logger.debug("i+")
            else:
                # if j is directly ahead of i, we can step both forward
                i += 1
                j += 1
                logger.debug("i=j+")
    return n_overlaps, total_overlap


def test_compute_total_overlap() -> None:
    # Simple test
    events = [
        Event(
            timestamp=datetime(2019, 1, 1, 12, tzinfo=timezone.utc),
            duration=timedelta(hours=1),
        ),
        Event(
            timestamp=datetime(2019, 1, 1, 12, 30, tzinfo=timezone.utc),
            duration=timedelta(hours=1),
        ),
    ]
    assert compute_total_overlap(events) == (1, timedelta(minutes=30))

    # Test with multiple overlaps in sequence after long event
    events = [
        Event(
            timestamp=datetime(2019, 1, 1, 12, tzinfo=timezone.utc),
            duration=timedelta(hours=2),
        ),
        Event(
            timestamp=datetime(2019, 1, 1, 12, 30, tzinfo=timezone.utc),
            duration=timedelta(hours=1),
        ),
        Event(
            timestamp=datetime(2019, 1, 1, 13, 30, tzinfo=timezone.utc),
            duration=timedelta(hours=1),
        ),
    ]
    assert compute_total_overlap(events) == (2, timedelta(minutes=90))

    # Test with multiple overlaps in sequence after long event, with inter-overlap overlap
    events = [
        Event(
            timestamp=datetime(2019, 1, 1, 12, tzinfo=timezone.utc),
            duration=timedelta(hours=2),
        ),
        Event(
            timestamp=datetime(2019, 1, 1, 12, 30, tzinfo=timezone.utc),
            duration=timedelta(hours=1),
        ),
        Event(
            timestamp=datetime(2019, 1, 1, 13, 15, tzinfo=timezone.utc),
            duration=timedelta(minutes=15),
        ),
    ]
    assert compute_total_overlap(events) == (2, timedelta(minutes=75))


def event_categories(e: Event) -> List[str]:
    """
    Returns the categories an event is assigned to: its assigned category and all its parents.

    Uses ``$category_path`` (set by ``classify``) if available, otherwise falls
    back to splitting ``$category_hierarchy`` into its segments.
    Note that the fallback cannot tell an appended app name (``include_app=True``)
    apart from a category, and may be truncated by ``max_category_depth``.
    """
    if "$category_path" in e.data:
        return list(e.data["$category_path"])
    return [c.strip() for c in e.data["$category_hierarchy"].split("->")]


def in_category(e: Event, category: str) -> bool:
    """
    Returns True if the event belongs to ``category`` (or one of its subcategories).

    Matches whole category names exactly, so "P" does not match "Programming".
    A hierarchy like "Work -> Programming" (as produced by ``time_per_category``)
    matches events whose category path starts with those categories.
    An empty category matches all events.
    """
    if not category:
        return True
    path = event_categories(e)
    if "->" in category:
        segments = [c.strip() for c in category.split("->")]
        return path[: len(segments)] == segments
    return category in path


# TODO: Write test that ensures timezone localization is handled correctly
def categorytime_per_day(events, category):
    daily: Dict[date, float] = defaultdict(float)
    for e in events:
        if in_category(e, category):
            daily[e.timestamp.date()] += e.duration.total_seconds() / 3600.0
    if not daily:
        raise Exception("No events to calculate on")
    idx = pd.date_range(min(daily), max(daily), freq="D")
    return pd.Series([daily.get(d.date(), 0.0) for d in idx], index=idx, dtype=float)


def categorytimes_per_day(
    events: List[Event],
    categories: Optional[Iterable[str]] = None,
) -> pd.DataFrame:
    """Single-pass daily category hours DataFrame for all (or selected) categories.

    Equivalent to calling :func:`categorytime_per_day` per category and combining
    into a DataFrame with missing days filled with ``0.0``, but O(N) instead of
    O(C * N).
    """
    if not events:
        return pd.DataFrame(index=pd.DatetimeIndex([], freq="D"))

    plain_allowed: Optional[set] = None
    hier_selectors: List[Tuple[str, List[str]]] = []
    include_catchall = False
    if categories is not None:
        plain_allowed = set()
        for sel in categories:
            if not sel:
                include_catchall = True
            elif "->" in sel:
                hier_selectors.append((sel, [c.strip() for c in sel.split("->")]))
            else:
                plain_allowed.add(sel)

    cat_daily: Dict[str, Dict[date, float]] = defaultdict(lambda: defaultdict(float))
    min_d: Optional[date] = None
    max_d: Optional[date] = None

    for e in events:
        d = e.timestamp.date()
        hours = e.duration.total_seconds() / 3600.0
        path = event_categories(e)
        matched_any = False
        if include_catchall:
            cat_daily[""][d] += hours
            matched_any = True
        for cat in set(path):
            if plain_allowed is None or cat in plain_allowed:
                cat_daily[cat][d] += hours
                matched_any = True
        for sel, segments in hier_selectors:
            if path[: len(segments)] == segments:
                cat_daily[sel][d] += hours
                matched_any = True
        if matched_any:
            if min_d is None or d < min_d:
                min_d = d
            if max_d is None or d > max_d:
                max_d = d

    if not cat_daily or min_d is None or max_d is None:
        return pd.DataFrame(index=pd.DatetimeIndex([], freq="D"))

    idx = pd.date_range(min_d, max_d, freq="D")
    dates = [d.date() for d in idx]
    data = {
        cat: [day_map.get(d, 0.0) for d in dates] for cat, day_map in cat_daily.items()
    }
    return pd.DataFrame(data, index=idx, dtype=float)


# TODO: Refactor into categorytime_per_hour? (that you just pass a day of events to)
def categorytime_during_day(
    events: List[Event], category: str, day: datetime
) -> pd.Series:
    events = [e for e in events if in_category(e, category)]
    events = [e for e in events if e.timestamp > day]
    _events = []
    for e in events:
        _events.extend(split_event_on_hour(e))
    events = _events
    ts = pd.Series(
        [e.duration.total_seconds() / 3600 for e in events],
        index=pd.DatetimeIndex([e.timestamp for e in events]),
    )
    return ts.resample("1h").apply("sum")
