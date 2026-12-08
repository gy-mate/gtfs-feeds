import datetime

import pytest

from depot_trips_gtfs.bkv import build
from depot_trips_gtfs.bkv.build import BUILD_VERSION, days_to_process, exports_prefix_uri, list_sheets
from depot_trips_gtfs.bkv.feed_store import SheetSource
from depot_trips_gtfs.database import BuiltDay

TODAY = datetime.date(2026, 12, 8)
WINDOW_START = TODAY - datetime.timedelta(days=30)
COVERAGE = (datetime.date(2026, 12, 7), datetime.date(2027, 2, 1))
BKK_VERSION = "2894.20261208"


def sheet(day: datetime.date, version: str = "v1") -> SheetSource:
    return SheetSource(day, f"s3://example-public-bucket/example/export_{day}.xlsx", version)


def built(
    day: datetime.date, version: str = "v1", bkk_feed_version: str = BKK_VERSION, build_version: int = BUILD_VERSION
) -> BuiltDay:
    return BuiltDay(
        service_date=day,
        sheet_uri=sheet(day).uri,
        sheet_version=version,
        bkk_feed_version=bkk_feed_version,
        built_at=datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC),
        build_version=build_version,
    )


def todo(sources: list[SheetSource], days: list[BuiltDay]) -> list[datetime.date]:
    known = {day.service_date: day for day in days}

    return [source.day for source in days_to_process(sources, known, TODAY, COVERAGE, BKK_VERSION, WINDOW_START)]


def test_days_not_built_yet_are_built() -> None:
    assert todo([sheet(TODAY), sheet(datetime.date(2027, 1, 1))], []) == [TODAY, datetime.date(2027, 1, 1)]


def test_a_future_day_is_built_again_when_its_sheet_or_bkks_feed_changed() -> None:
    tomorrow = TODAY + datetime.timedelta(days=1)
    later = TODAY + datetime.timedelta(days=2)

    assert todo(
        [sheet(TODAY), sheet(tomorrow, "v2"), sheet(later)],
        [built(TODAY), built(tomorrow), built(later, bkk_feed_version="2893")],
    ) == [tomorrow, later]


def test_a_past_day_stays_as_it_was_built() -> None:
    yesterday = TODAY - datetime.timedelta(days=1)

    assert todo([sheet(yesterday, "v2")], [built(yesterday, bkk_feed_version="2893")]) == []


def test_a_past_day_never_built_is_built_while_bkks_feed_covers_it() -> None:
    covered, uncovered = datetime.date(2026, 12, 7), datetime.date(2026, 12, 6)

    assert todo([sheet(covered), sheet(uncovered)], []) == [covered]


def test_days_built_with_older_logic_are_built_again_while_bkks_feed_covers_them() -> None:
    yesterday, uncovered = TODAY - datetime.timedelta(days=1), datetime.date(2026, 12, 6)
    old = BUILD_VERSION - 1

    assert todo(
        [sheet(TODAY), sheet(yesterday), sheet(uncovered)],
        [built(TODAY, build_version=old), built(yesterday, build_version=old), built(uncovered, build_version=old)],
    ) == [yesterday, TODAY]


def test_days_outside_the_window_or_bkks_feed_are_left_alone() -> None:
    assert todo([sheet(WINDOW_START - datetime.timedelta(days=1)), sheet(datetime.date(2027, 2, 2))], []) == []


def test_sheets_on_s3_are_named_by_the_export_key(monkeypatch: pytest.MonkeyPatch) -> None:
    objects = [
        ("s3://example-public-bucket/example/export_2026-12-03.xlsx", '"a"'),
        ("s3://example-public-bucket/example/export_2026-10-30_2026-10-30.xlsx", '"b"'),
        ("s3://example-public-bucket/example/notes.txt", '"c"'),
    ]
    monkeypatch.setattr(build, "list_objects", lambda prefix: iter(objects))

    assert exports_prefix_uri() == "s3://example-public-bucket/example/export_"
    assert list_sheets(exports_prefix_uri()) == [
        SheetSource(datetime.date(2026, 12, 3), "s3://example-public-bucket/example/export_2026-12-03.xlsx", '"a"')
    ]
