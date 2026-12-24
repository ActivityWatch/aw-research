import argparse
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aw_research import classify as cl

EXAMPLE = Path(__file__).parent.parent / "categories.example.toml"


class FakeClient:
    """Answers like aw-server with one hour on GitHub, two hours ago."""

    client_hostname = "somebody-elses-computer"

    def __init__(self, *args, **kwargs):
        pass

    def query(self, query, timeperiods):
        assert f'hostname = "{self.client_hostname}"' in query
        # aw-client refuses times without a timezone
        assert all(t.tzinfo for period in timeperiods for t in period)
        start = datetime.now(timezone.utc) - timedelta(hours=2)
        event = {
            "timestamp": start.isoformat(),
            "duration": 3600,
            "data": {"app": "Firefox", "title": "GitHub"},
        }
        return [[event]]


@pytest.fixture(autouse=True)
def clean_directory(monkeypatch, tmp_path):
    for attr in ["classes", "parent_categories"]:
        monkeypatch.setattr(cl, attr, getattr(cl, attr))
    monkeypatch.setattr(cl, "ActivityWatchClient", FakeClient)
    monkeypatch.chdir(tmp_path)


def _run(*argv):
    cl._main(cl._build_argparse(argparse.ArgumentParser()).parse_args(argv))


def test_summary_needs_no_private_files(capsys):
    shutil.copy(EXAMPLE, "categories.toml")
    _run("summary")
    assert "1h      0s    Work -> Programming" in capsys.readouterr().out


def test_summary_with_start_date(capsys):
    shutil.copy(EXAMPLE, "categories.toml")
    _run("--start", f"{datetime.now() - timedelta(days=2):%Y-%m-%d}", "summary")
    assert "Total time: 1:00:00" in capsys.readouterr().out


def test_period_without_events(capsys):
    shutil.copy(EXAMPLE, "categories.toml")
    _run("--start", "2020-01-01", "--end", "2020-01-02", "summary")
    assert "No events between" in capsys.readouterr().out


def test_missing_categories_says_what_to_do():
    with pytest.raises(SystemExit, match="categories.example.toml"):
        _run("summary")
