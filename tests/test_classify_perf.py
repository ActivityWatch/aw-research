from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from aw_core import Event

import aw_research.classify as cls
from aw_research.util import categorytime_per_day, categorytimes_per_day


@pytest.fixture(autouse=True)
def _restore_classes(monkeypatch):
    monkeypatch.setattr(cls, "classes", cls.classes)
    monkeypatch.setattr(cls, "parent_categories", cls.parent_categories)
    monkeypatch.setattr(cls, "_compiled_cache", None)


def _ev(day: int, hours: float, title=None, app=None, url=None) -> Event:
    data = {}
    if title is not None:
        data["title"] = title
    if app is not None:
        data["app"] = app
    if url is not None:
        data["url"] = url
    return Event(
        timestamp=datetime(2026, 3, day, 12, tzinfo=timezone.utc),
        duration=timedelta(hours=hours),
        data=data,
    )


def test_classify_handles_literals_regexes_newlines_and_nulls():
    rules = [
        ("(?!)", "Work", None),
        (r"(?i)github|gitlab|[Pp]ython", "Programming", "Work"),
        (r"^Docs$|Google Docs", "Docs", "Work"),
        (r"multi\nline|foo\s+bar", "Whitespace", None),
        (r"[invalid(", "Broken", None),
    ]
    cls._init_classes(new_classes=rules)

    events = [
        _ev(1, 1.0, title="GitHub PR", app="Firefox"),
        _ev(1, 0.5, title="python tutorial", app="Code"),
        _ev(1, 0.25, title="Docs", app="Browser"),
        _ev(1, 0.25, title="Not Docs Here", app="Browser"),
        _ev(2, 1.0, title="multi\nline title", app="Editor"),
        _ev(2, 0.5, title="foo   bar", app="Editor"),
        _ev(2, 0.5, title=None, app="Unknown"),
        _ev(3, 2.0, title="Random", app="Random"),
    ]
    out = cls.classify(events)

    assert out[0].data["$category_path"] == ["Work", "Programming"]
    assert out[1].data["$category_path"] == ["Work", "Programming"]
    assert out[2].data["$category_path"] == ["Work", "Docs"]
    assert out[3].data["$category_path"] == ["Uncategorized"]
    assert out[4].data["$category_path"] == ["Whitespace"]
    assert out[5].data["$category_path"] == ["Whitespace"]
    assert out[6].data["$category_path"] == ["Uncategorized"]
    assert out[7].data["$category_path"] == ["Uncategorized"]

    # Mutating one event's $tags or $category_path must not leak to another event
    out[0].data["$tags"].add("Extra")
    out[0].data["$category_path"].append("Extra")
    assert "Extra" not in out[1].data["$tags"]
    assert "Extra" not in out[1].data["$category_path"]


def test_classify_empty_events():
    cls._init_classes(new_classes=[("GitHub", "Programming", None)])
    assert cls.classify([]) == []


def test_categorytimes_per_day_matches_categorytime_per_day():
    rules = [
        ("(?!)", "Work", None),
        ("GitHub", "Programming", "Work"),
        ("YouTube", "Video", "Media"),
        ("(?!)", "Media", None),
    ]
    cls._init_classes(new_classes=rules)
    events = cls.classify(
        [
            _ev(1, 1.5, title="GitHub"),
            _ev(1, 0.5, title="YouTube"),
            _ev(3, 2.0, title="GitHub"),
            _ev(3, 1.0, title="Other"),
        ]
    )

    df = categorytimes_per_day(events)
    assert list(df.index) == list(pd.date_range("2026-03-01", "2026-03-03", freq="D"))
    assert set(df.columns) == {"Work", "Programming", "Media", "Video", "Uncategorized"}

    for cat in df.columns:
        s = categorytime_per_day(events, cat)
        aligned = s.reindex(df.index, fill_value=0.0)
        assert (df[cat] - aligned).abs().max() < 1e-12

    # Hierarchy prefix and empty-string catch-all selectors match categorytime_per_day
    sel_df = categorytimes_per_day(
        events, categories=["Work -> Programming", "Media", ""]
    )
    assert set(sel_df.columns) == {"Work -> Programming", "Media", ""}
    for sel in sel_df.columns:
        s = categorytime_per_day(events, sel)
        aligned = s.reindex(sel_df.index, fill_value=0.0)
        assert (sel_df[sel] - aligned).abs().max() < 1e-12

    assert categorytimes_per_day([]).empty


def test_classify_unicode_ignorecase_and_separator_escape_safety():
    """Unicode re.IGNORECASE folding (s <-> ſ, σ <-> ς) and \\x0a / char-range
    patterns must match Python re.search semantics identically."""
    rules = [
        (r"(?i)s", "LongS", None),
        (r"(?i)σ", "Sigma", None),
        (r"\x0a", "EscapedNewline", None),
        (r"[\t-\r]", "RangeWithNewline", None),
    ]
    cls._init_classes(new_classes=rules)

    events = [
        _ev(1, 1.0, title="\u017f"),  # ſ matches (?i)s
        _ev(1, 1.0, title="\u03c2"),  # ς matches (?i)σ
        _ev(1, 1.0, title="foo"),
        _ev(1, 1.0, title="bar"),
    ]
    out = cls.classify(events)
    assert "LongS" in out[0].data["$tags"]
    assert "Sigma" in out[1].data["$tags"]
    assert out[2].data["$tags"] == {"Uncategorized"}
    assert out[3].data["$tags"] == {"Uncategorized"}
