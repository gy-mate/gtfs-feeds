import dataclasses
import datetime
import json
from array import array
from collections.abc import Collection
from email.message import EmailMessage

import pytest
from sqlalchemy import Engine, text

from depot_trips_gtfs.bkv.depots import PublishingRules
from depot_trips_gtfs.bkv.feed_store import BkkRows, FeedStore, ProcessedDay, SheetSource
from depot_trips_gtfs.bkv.open_paths import OpenCandidate, OpenPath, open_paths, report_open_paths
from depot_trips_gtfs.bkv.schedule import ChainOnService, chains_on_services
from depot_trips_gtfs.bkv.sheet import DepotSheet, SheetRow
from depot_trips_gtfs.database import upgrade
from depot_trips_gtfs.gtfs import Stop, TramFeed, Trip, TripStops
from depot_trips_gtfs.notify import ErrorMail, ErrorReporter, MemoryEpisodeStore
from depot_trips_gtfs.paths import PathFinder, TramNetwork

DAY = datetime.date(2027, 1, 10)
NOW = datetime.datetime(2026, 12, 31, 3, 0, tzinfo=datetime.UTC)
SERVICE = "D21718AHC-0011"

# A to D two ways, as fast: line 4 via B (1,000 m along the shapes), line 6 via C (2,000 m). The depot is beside A.
STOPS = {
    stop_id: Stop(stop_id, f"{stop_id} stop", lat, lon)
    for stop_id, lat, lon in (("A", 47.50, 19.00), ("B", 47.505, 19.00), ("C", 47.50, 19.01), ("D", 47.51, 19.00))
}
GATE = Stop("G", "Depot gate", 47.498, 19.00)


def _row(**changed: object) -> SheetRow:
    row = SheetRow("FG", "3040", "A", "HC", "96", 19860, 21780, "D", "D stop", "DEP", "Depot", True)

    return dataclasses.replace(row, **changed)


def _chains(*rows: SheetRow) -> tuple[list[ChainOnService], PathFinder]:
    trips = {}
    for trip_id, line, stop_ids, metres in (
        ("T4", "3040", ("D", "B", "A"), [0, 500, 1000]),
        ("T6", "3060", ("D", "C", "A"), [0, 1000, 2000]),
    ):
        trips[trip_id] = (
            Trip(trip_id, line, SERVICE, f"D21718_{line}_96_1", "", "", ""),
            TripStops(stop_ids, array("i", [0, 120, 240]), array("i", [0, 120, 240]), array("d", metres)),
        )
    feed = TramFeed(
        stops=dict(STOPS),
        routes={"3040": "4", "3060": "6"},
        trips={trip_id: trip for trip_id, (trip, _) in trips.items()},
        trip_stops={trip_id: stops for trip_id, (_, stops) in trips.items()},
        service_dates={},
    )
    network = TramNetwork(feed, {"DEP": "G"}, [GATE], {"G": ("A",)})
    finder = PathFinder(network, {})
    rules = PublishingRules(frozenset({"G"}), {}, frozenset())

    return chains_on_services(DepotSheet(DAY, list(rows)), feed, network, finder, rules, running={SERVICE}), finder


def _open(*rows: SheetRow, straight_hops: Collection[tuple[str, str]] = ()) -> list[OpenPath]:
    chains, finder = _chains(*rows)

    return open_paths(chains, straight_hops, finder, {"3040": "4", "3060": "6"})


def test_a_run_with_several_possible_routes_is_open_and_not_published() -> None:
    [path] = _open(_row(routing_code="T027"))

    assert (path.problem, path.from_code, path.to_code, path.line) == ("ambiguous", "D", "DEP", "4")
    assert not path.published
    assert {tuple(stop_id for stop_id, _ in candidate.stops) for candidate in path.candidates} == {
        ("D", "B", "A", "G"),
        ("D", "C", "A", "G"),
    }


def test_a_run_whose_end_is_unknown_is_open_without_candidates() -> None:
    [path] = _open(_row(from_code="X", from_name="Nowhere"))

    assert (path.problem, path.from_name, path.candidates) == ("unknown_stop", "Nowhere", ())


def test_a_run_its_route_length_settles_isnt_open() -> None:
    assert _open(_row(route_metres=1220)) == []


def test_a_run_without_passengers_isnt_open() -> None:
    # From D to A, which has two routes, without passengers; then with passengers to the depot, which has one.
    empty = _row(to_code="A", to_name="A stop", end_seconds=20500, carries_passengers=False)
    boarding = _row(from_code="A", from_name="A stop", start_seconds=20500)

    [chain] = _chains(empty, boarding)[0]

    assert [trip.stop_ids for trip in chain.trips] == [("D", "A"), ("A", "G")]
    assert _open(empty, boarding) == []


def test_a_hop_with_a_straight_line_is_open_whatever_the_runs_length() -> None:
    [path] = _open(_row(route_metres=1220, routing_code="T027"), straight_hops={("B", "A"), ("C", "A")})

    assert (path.problem, path.from_code, path.to_name, path.route_metres) == ("straight_line", "B", "A stop", None)
    assert path.published


TERMINI = (("F02461", "Széll Kálmán tér M"), ("009644", "Hungária kocsiszín"))


def _example(**changed: object) -> OpenPath:
    path = OpenPath(
        "ambiguous",
        "003029",
        "Széll Kálmán tér M",
        "003114",
        "Hungária kocsiszín",
        line="4",
        vehicle_number="96",
        activity="FG",
        start_seconds=19860,
        end_seconds=21780,
        route_metres=8290,
        routing_code="T027",
        published=False,
        candidates=(OpenCandidate(2546, 12369, TERMINI, fits=False),),
    )

    return dataclasses.replace(path, **changed)


def _report(
    caplog: pytest.LogCaptureFixture, *runs: tuple[datetime.date, OpenPath], now: datetime.datetime = NOW
) -> dict:
    caplog.clear()
    report_open_paths(runs, now)
    [record] = caplog.records

    return vars(record) | {"text": record.getMessage()}


def test_the_mail_says_what_is_open_and_holds_a_text_to_paste(caplog: pytest.LogCaptureFixture) -> None:
    report = _report(caplog, (DAY, _example()))

    assert report["mail_subject"] == "1 tram path needs your decision"
    assert report["text"] == (
        "The build couldn't settle the path of 1 depot run, so it isn't published. To decide, paste everything below "
        "the line to Claude Code in the gtfs-feeds repository."
    )
    line, instructions, path = report["mail_details"].split("\n\n")
    assert line == "---"
    assert "First check the captured realtime data for proof" in instructions
    assert "recommend a time slot in which I should capture" in instructions
    assert path.splitlines() == [
        "PATH 1: 003029 Széll Kálmán tér M → 003114 Hungária kocsiszín: several routes are possible",
        "  Sheet: 8,290 m (Útv. hossz), T027 (Útv. vez.)",
        "  Runs:",
        "  - Sun 10 Jan 2027, 05:31 – 06:03, line 4, vehicle 96, pull-in, not published",
        "  Capture slot for the next run: Sun 10 Jan 2027, 05:16 – 06:18",
        "  None of these routes is as long as the sheet's, so the run probably takes another one:",
        "  A: 42 min, 12,369 m: F02461 Széll Kálmán tér M, 009644 Hungária kocsiszín",
    ]


def test_the_routes_as_long_as_the_sheets_are_marked(caplog: pytest.LogCaptureFixture) -> None:
    candidates = (OpenCandidate(2546, 12369, TERMINI, fits=False), OpenCandidate(2600, 8236, TERMINI, fits=True))

    details = _report(caplog, (DAY, _example(candidates=candidates)))["mail_details"]

    assert "None of these routes" not in details
    assert "  A: 42 min, 12,369 m: " in details
    assert "  B: 43 min, 8,236 m (as the sheet): " in details


def test_without_a_length_on_the_sheet_no_route_is_judged_by_it(caplog: pytest.LogCaptureFixture) -> None:
    [path] = _open(_row())

    assert [candidate.fits for candidate in path.candidates] == [None, None]
    assert "None of these routes" not in _report(caplog, (DAY, path))["mail_details"]


def test_the_capture_slot_is_the_next_runs_over_midnight_too(caplog: pytest.LogCaptureFixture) -> None:
    earlier = DAY - datetime.timedelta(days=1)
    late = _example(start_seconds=23 * 3600 + 50 * 60, end_seconds=24 * 3600 + 20 * 60)
    after_the_first = datetime.datetime(2027, 1, 9, 12, 0, tzinfo=datetime.UTC)

    details = _report(caplog, (earlier, _example()), (earlier, late), now=after_the_first)["mail_details"]

    assert "  - Sat 9 Jan 2027, 23:50 – Sun 10 Jan 2027, 00:20, line 4" in details
    assert "Capture slot for the next run: Sat 9 Jan 2027, 23:35 – Sun 10 Jan 2027, 00:35" in details


def test_a_path_whose_runs_are_over_has_no_capture_slot(caplog: pytest.LogCaptureFixture) -> None:
    after = datetime.datetime(2027, 1, 10, 12, 0, tzinfo=datetime.UTC)

    assert "Capture slot" not in _report(caplog, (DAY, _example()), now=after)["mail_details"]


def test_a_paths_many_runs_are_counted_and_every_path_is_listed(caplog: pytest.LogCaptureFixture) -> None:
    days = [DAY + datetime.timedelta(days=number) for number in range(7)]
    straight = _example(problem="straight_line", route_metres=None, routing_code=None, published=True, candidates=())

    report = _report(caplog, *((day, _example()) for day in days), (DAY, straight))

    assert report["mail_subject"] == "2 tram paths need your decision"
    assert report["text"].startswith(
        "The build couldn't settle the path of 7 depot runs, so they aren't published. OSM's tracks don't connect "
        "1 pair of stops, so the shapes of 1 published depot run have a straight line there."
    )
    assert "  - and 2 more, the last on Sat 16 Jan 2027" in report["mail_details"]
    assert "PATH 2: " in report["mail_details"]


def test_nothing_is_reported_while_nothing_is_open(caplog: pytest.LogCaptureFixture) -> None:
    report_open_paths([], NOW)

    assert caplog.records == []


def test_a_list_of_open_paths_is_mailed_once_and_answered_when_it_changes() -> None:
    store, sent = MemoryEpisodeStore(), []

    def send(message: EmailMessage) -> str:
        sent.append(message)

        return f"ses-{len(sent)}"

    def build(*runs: tuple[datetime.date, OpenPath]) -> list[str]:
        """One build that finds these runs open; the subjects it mails."""
        before = len(sent)
        error_mail = ErrorMail("build", ErrorReporter("build", store, send, "owner@example.com"))
        error_mail.start()
        report_open_paths(runs, NOW)
        error_mail.finish(succeeded=True)

        return [message["Subject"] for message in sent[before:]]

    later = DAY + datetime.timedelta(days=1)
    other = _example(from_code="F01220")

    assert build((DAY, _example())) == ["1 tram path needs your decision"]
    assert "PATH 1: 003029" in sent[0].get_content()
    # The same path on other days is the same decision.
    assert build((DAY, _example())) == []
    assert build((later, _example())) == []
    assert build((later, _example()), (later, other)) == [
        "2 tram paths need your decision",
        "Re: 1 tram path needs your decision",
    ]
    assert build() == ["Re: 2 tram paths need your decision"]


def test_an_open_path_is_the_same_after_being_stored_as_json() -> None:
    assert OpenPath.from_json(json.loads(json.dumps(_example().to_json()))) == _example()


def test_open_paths_stay_with_their_day_until_it_is_built_again(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    store = FeedStore(postgres_engine)
    later = DAY + datetime.timedelta(days=1)

    def load(day: datetime.date, *paths: OpenPath) -> None:
        processed = ProcessedDay(SheetSource(day, f"s3://bucket/{day}.xlsx", '"etag"'), [], list(paths))
        empty = TramFeed({}, {}, {}, {}, {})
        store.load([processed], empty, {}, {}, BkkRows([], [], []), "1", datetime.date(2026, 12, 1), NOW)

    load(DAY, _example())
    load(later, _example(vehicle_number="97"))

    assert store.open_paths(DAY) == [(DAY, _example()), (later, _example(vehicle_number="97"))]
    assert store.open_paths(later) == [(later, _example(vehicle_number="97"))]

    load(DAY)

    assert store.open_paths(DAY) == [(later, _example(vehicle_number="97"))]


def test_days_built_before_open_paths_were_kept_have_none(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO gtfs_schedule.built_days (service_date, sheet_uri, sheet_version, bkk_feed_version, "
                "built_at) VALUES (:day, 's3://bucket/a.xlsx', 'v', '1', :now)"
            ),
            {"day": DAY, "now": NOW},
        )

    assert FeedStore(postgres_engine).open_paths(DAY) == []
