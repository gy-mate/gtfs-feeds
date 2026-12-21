"""The check before upload: gtfsclean and the GTFS validator, here as stand-in scripts on PATH."""

import datetime
import json
from pathlib import Path

import pytest

from depot_trips_gtfs.bkv import build
from depot_trips_gtfs.bkv.feed_store import FeedStore
from depot_trips_gtfs.feed_checks import feed_errors

ZIP = Path("feed.zip")


def tool(folder: Path, name: str, body: str) -> None:
    script = folder / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)


def validator_reporting(folder: Path, notices: list[dict]) -> None:
    """A stand-in validator that writes a report.json holding the notices into its --output_base."""
    report = json.dumps({"notices": notices})
    tool(
        folder,
        "gtfs-validator",
        'while [ $# -gt 0 ]; do [ "$1" = --output_base ] && out="$2"; shift; done\n'
        f"mkdir -p \"$out\" && printf '%s' '{report}' > \"$out/report.json\"",
    )


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty folder that is the whole PATH, apart from sh's own."""
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")

    return tmp_path


def test_a_feed_both_tools_accept_passes_with_warnings(tools: Path) -> None:
    tool(tools, "gtfsclean", "exit 0")
    validator_reporting(tools, [{"code": "feed_expiration_date30_days", "severity": "WARNING", "totalNotices": 1}])

    assert feed_errors(ZIP) == []


def test_a_feed_gtfsclean_cant_read_is_an_error(tools: Path) -> None:
    tool(
        tools,
        "gtfsclean",
        "echo \"in shape 'BKV_DEPOT_b5c9c633e434' for point with seq=72 shape_dist_traveled does not increase\"\n"
        "exit 1",
    )
    validator_reporting(tools, [])

    [error] = feed_errors(ZIP)

    assert error.startswith("gtfsclean can't read the feed") and "BKV_DEPOT_b5c9c633e434" in error


def test_the_validators_errors_are_errors(tools: Path) -> None:
    tool(tools, "gtfsclean", "exit 0")
    validator_reporting(
        tools,
        [
            {
                "code": "decreasing_shape_distance",
                "severity": "ERROR",
                "totalNotices": 34,
                "sampleNotices": [{"shapeId": "BKV_DEPOT_b5c9c633e434"}],
            },
            {"code": "unknown_column", "severity": "INFO", "totalNotices": 1},
        ],
    )

    [error] = feed_errors(ZIP)

    assert "decreasing_shape_distance ×34" in error and "BKV_DEPOT_b5c9c633e434" in error


def test_a_missing_tool_is_an_error(tools: Path) -> None:
    validator_reporting(tools, [])

    assert feed_errors(ZIP) == ["gtfsclean isn't installed, so the feed can't be checked"]


class StoreWithoutExports(FeedStore):
    """A store that never exported a feed, without a database."""

    def __init__(self) -> None:
        pass

    def last_export_sha256(self) -> None:
        return None


def test_a_feed_with_errors_isnt_uploaded(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads = []
    monkeypatch.setattr(build, "feed_errors", lambda path: ["gtfsclean can't read the feed: …"])
    monkeypatch.setattr(build, "upload_file", lambda *args: uploads.append(args))
    files = {"feed_info.txt": (["feed_version"], [{"feed_version": "v"}])}
    now = datetime.datetime(2026, 12, 21, tzinfo=datetime.UTC)

    uploaded = build._upload_if_changed(StoreWithoutExports(), files, ZIP, now)

    assert not uploaded and uploads == []
