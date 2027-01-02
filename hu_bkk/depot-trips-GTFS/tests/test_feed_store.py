import datetime
from dataclasses import replace
from decimal import Decimal

import pytest
from alembic import command
from sqlalchemy import Engine, select, text

from depot_trips_gtfs.bkv.build import feed_start
from depot_trips_gtfs.bkv.feed_store import (
    BkkRows,
    DatabaseChainSource,
    DatabasePassedStops,
    FeedStore,
    ProcessedDay,
    SheetSource,
    content_sha256,
)
from depot_trips_gtfs.bkv.schedule import ChainOnService, RegularTripLink, RunTrip, trip_suffix
from depot_trips_gtfs.bkv.sheet import Chain, SheetRow
from depot_trips_gtfs.database import FeedShape, alembic_config, upgrade
from depot_trips_gtfs.gtfs import ShapePoint, Stop, TramFeed, Trip
from depot_trips_gtfs.realtime.predict import NextTrip, PassedStop
from depot_trips_gtfs.shapes import Course, Shape

NOW = datetime.datetime(2026, 12, 8, 18, 51, tzinfo=datetime.UTC)
SERVICE = "D22420K1HPMAA-081"
FEED_INFO = {"feed_publisher_name": "Example"}

STOPS = {
    "007967": Stop("007967", "Kelenföld vasútállomás M", 47.465755, 19.021871),
    "F00001": Stop("F00001", "Depot gate", 47.4600000, 19.0200000),
    "091817": Stop("091817", "Lehel utca", 47.5, 19.05),
}
BKK = BkkRows(
    agency=[
        {
            "agency_id": "BKK",
            "agency_name": "BKK",
            "agency_url": "http://www.bkk.hu",
            "agency_timezone": "Europe/Budapest",
            "agency_lang": "hu",
            "agency_phone": "+36 1 3 255 255",
        }
    ],
    routes=[
        {"agency_id": "BKK", "route_id": "3010", "route_short_name": "1", "route_type": "0", "route_sort_order": "15"}
    ],
    stops=[
        {
            "stop_id": "007967",
            "stop_name": "Kelenföld vasútállomás M",
            "stop_lat": "47.465755",
            "stop_lon": "19.021871",
        },
        {"stop_id": "F00001", "stop_name": "Depot gate", "stop_lat": "47.4600000", "stop_lon": "19.0200000"},
        {
            "stop_id": "091817",
            "stop_name": "Lehel utca",
            "stop_lat": "47.5",
            "stop_lon": "19.05",
            "wheelchair_boarding": "1",
        },
    ],
)
FEED = TramFeed(
    stops=STOPS,
    routes={},
    trips={"REGULAR": Trip("REGULAR", "3010", SERVICE, "", "", "2", "2")},
    trip_stops={},
    service_dates={},
)
WINDOW_START = datetime.date(2026, 11, 1)
SEQUENCE: tuple[str, ...] = ("007967", "091817")
SHAPES = {
    Course(SEQUENCE): Shape(
        "BKV_DEPOT_abc",
        [ShapePoint(47.465755, 19.021871, 0.0), ShapePoint(47.5, 19.05, 4321.04)],
        [0.0, 4321.04],
    )
}


def pull_out(day: datetime.date, start: int = 3 * 3600 + 42 * 60) -> ProcessedDay:
    """A pull-out from the depot gate, published from Kelenföld to Lehel utca."""
    row = SheetRow("GF", "3010", "K1", "HP", "1", start, start + 600, "F00001", "Gate", "F01184", "Lehel", True)
    trip = RunTrip(
        trip_id=f"{SERVICE}_{trip_suffix(row)}",
        row=row,
        stop_ids=("F00001", *SEQUENCE),
        times=(start, start + 120, start + 600),
        published_from=1,
        published_to=2,
    )
    chain = ChainOnService(
        SERVICE,
        Chain("GF", "3010", "1", [row]),
        RegularTripLink("REGULAR", "091817", start + 700, True),
        [trip],
    )

    return ProcessedDay(SheetSource(day, f"s3://bucket/export_{day}.xlsx", f'"etag-{day}"'), [chain])


def loaded(engine: Engine, *days: ProcessedDay, window_start: datetime.date = datetime.date(2026, 11, 1)) -> FeedStore:
    upgrade(engine)
    store = FeedStore(engine)
    store.load(days, FEED, STOPS, SHAPES, BKK, "2894.20261208", window_start, NOW)

    return store


def test_each_days_first_departure_is_its_first_published_trips(postgres_engine: Engine) -> None:
    first, second = datetime.date(2026, 12, 8), datetime.date(2026, 12, 9)
    # The runs leave the gate at 3:42 and 3:30, and take passengers from two minutes later.
    store = loaded(postgres_engine, pull_out(first), pull_out(second, start=3 * 3600 + 30 * 60))

    assert store.first_departures(first) == {first: 3 * 3600 + 44 * 60, second: 3 * 3600 + 32 * 60}
    assert store.first_departures(second) == {second: 3 * 3600 + 32 * 60}


def test_the_feed_starts_with_its_first_published_trip() -> None:
    first, second, third = (datetime.date(2026, 12, day) for day in (7, 8, 9))
    stored = {first: 3 * 3600 + 20 * 60, second: 3 * 3600}

    assert feed_start([pull_out(third)], stored) == datetime.datetime(2026, 12, 7, 2, 20, tzinfo=datetime.UTC)
    # A day built again starts with its new trips.
    assert feed_start([pull_out(first)], stored) == datetime.datetime(2026, 12, 7, 2, 44, tzinfo=datetime.UTC)
    assert feed_start([pull_out(second)], {}) == datetime.datetime(2026, 12, 8, 2, 44, tzinfo=datetime.UTC)
    assert feed_start([], {}) is None


def test_identical_days_share_one_feed_service(postgres_engine: Engine) -> None:
    store = loaded(postgres_engine, pull_out(datetime.date(2026, 12, 8)), pull_out(datetime.date(2026, 12, 9)))

    files = store.files(FEED_INFO)

    service_id = f"{SERVICE}_20261208"
    assert files["calendar_dates.txt"] == (
        ["service_id", "date", "exception_type"],
        [
            {"service_id": service_id, "date": "20261208", "exception_type": "1"},
            {"service_id": service_id, "date": "20261209", "exception_type": "1"},
        ],
    )
    [trip] = files["trips.txt"][1]
    assert trip == {
        "route_id": "3010",
        "trip_id": f"{service_id}_GF_3010_1_0342",
        "service_id": service_id,
        "trip_headsign": "Lehel utca",
        "direction_id": "",
        "block_id": "D22420_3010_1_GF0342",
        "shape_id": "BKV_DEPOT_abc",
        "wheelchair_accessible": "2",
        "bikes_allowed": "2",
    }
    assert files["stop_times.txt"][1] == [
        {
            "trip_id": trip["trip_id"],
            "stop_id": "007967",
            "arrival_time": "03:44:00",
            "departure_time": "03:44:00",
            "stop_sequence": "1",
            "stop_headsign": "",
            "pickup_type": "",
            "drop_off_type": "",
            "shape_dist_traveled": "0.0",
        },
        {
            "trip_id": trip["trip_id"],
            "stop_id": "091817",
            "arrival_time": "03:52:00",
            "departure_time": "03:52:00",
            "stop_sequence": "2",
            "stop_headsign": "",
            "pickup_type": "",
            "drop_off_type": "",
            "shape_dist_traveled": "4321.0",
        },
    ]
    assert [row["stop_id"] for row in files["stops.txt"][1]] == ["007967", "091817"]
    assert files["stops.txt"][1][0]["stop_lat"] == "47.465755"
    assert files["routes.txt"][1][0]["route_sort_order"] == "15"
    assert files["shapes.txt"][1][1]["shape_dist_traveled"] == "4321.0"
    assert files["feed_info.txt"] == (
        ["feed_publisher_name", "feed_start_date", "feed_end_date", "feed_version"],
        [
            {
                "feed_publisher_name": "Example",
                "feed_start_date": "20261208",
                "feed_end_date": "20261209",
                "feed_version": "2894.20261208+sheets20261208-20261209",
            }
        ],
    )


def test_days_that_differ_get_feed_services_of_their_own(postgres_engine: Engine) -> None:
    store = loaded(
        postgres_engine,
        pull_out(datetime.date(2026, 12, 8)),
        pull_out(datetime.date(2026, 12, 9), start=4 * 3600),
    )

    calendar = store.files(FEED_INFO)["calendar_dates.txt"][1]

    assert [(row["service_id"], row["date"]) for row in calendar] == [
        (f"{SERVICE}_20261208", "20261208"),
        (f"{SERVICE}_20261209", "20261209"),
    ]


def test_the_realtime_chains_carry_every_stop_and_the_zips_trip_ids(postgres_engine: Engine) -> None:
    loaded(postgres_engine, pull_out(datetime.date(2026, 12, 8)), pull_out(datetime.date(2026, 12, 9)))

    chains = DatabaseChainSource(postgres_engine).chains(datetime.date(2026, 12, 9), datetime.date(2026, 12, 10))

    [chain] = chains
    assert chain.dates == frozenset({datetime.date(2026, 12, 9)})
    assert chain.link is not None and chain.link.trip_id == "REGULAR"
    [trip] = chain.trips
    assert trip.trip_id == f"{SERVICE}_20261208_GF_3010_1_0342"
    assert [stop.stop_id for stop in trip.stops] == ["F00001", *SEQUENCE]
    assert (trip.published_from, trip.published_to) == (1, 2)


def test_days_before_the_window_go_with_the_shapes_only_they_used(postgres_engine: Engine) -> None:
    store = loaded(postgres_engine, pull_out(datetime.date(2026, 11, 1)))
    source = DatabaseChainSource(postgres_engine)
    version = source.version()

    store.load([], None, {}, {}, BkkRows([], [], []), "2894.20261208", datetime.date(2026, 11, 2), NOW)

    assert store.window() is None
    assert source.version() != version
    with postgres_engine.connect() as connection:
        assert connection.scalars(select(FeedShape.shape_id)).all() == []


def test_a_day_built_again_replaces_its_rows(postgres_engine: Engine) -> None:
    day = datetime.date(2026, 12, 8)
    store = loaded(postgres_engine, pull_out(day))

    store.load([pull_out(day, start=5 * 3600)], FEED, STOPS, SHAPES, BKK, "2895", datetime.date(2026, 11, 1), NOW)

    [trip] = store.files(FEED_INFO)["trips.txt"][1]
    assert trip["trip_id"].endswith("_GF_3010_1_0500")
    assert store.built_days()[day].bkk_feed_version == "2895"


def test_an_unchanged_feed_has_the_same_hash(postgres_engine: Engine) -> None:
    store = loaded(postgres_engine, pull_out(datetime.date(2026, 12, 8)))
    sha256 = content_sha256(store.files(FEED_INFO))

    store.record_export("v", sha256, NOW)

    assert store.last_export_sha256() == sha256 == content_sha256(store.files(FEED_INFO))


def test_passed_stops_outlive_the_process_and_keep_their_first_time(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    store = DatabasePassedStops(postgres_engine)
    day = datetime.date(2026, 12, 9)
    first, later = 1_796_847_000, 1_796_847_090

    store.record([PassedStop(day, "RUN", 0, first), PassedStop(day, "RUN", 1, later)])
    store.record([PassedStop(day, "RUN", 0, later)])

    assert store.load(day, day) == {(day, "RUN"): {0: first, 1: later}}


def test_the_last_stop_really_used_is_kept_once_it_is_known(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    store = DatabasePassedStops(postgres_engine)
    day = datetime.date(2026, 12, 12)
    first, later = 1_797_056_000, 1_797_056_090

    store.record([PassedStop(day, "RUN", 7, first)])
    assert store.used_last_stops(day, day) == {}

    store.record([PassedStop(day, "RUN", 7, later, "F00568")])
    store.record([PassedStop(day, "RUN", 7, later, "082201"), PassedStop(day, "RUN", 6, first)])

    assert store.used_last_stops(day, day) == {(day, "RUN"): "F00568"}
    assert store.load(day, day) == {(day, "RUN"): {6: first, 7: first}}


def test_the_last_stop_shown_is_kept_beside_the_one_used(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    store = DatabasePassedStops(postgres_engine)
    day, ended = datetime.date(2027, 1, 2), 1_798_862_760

    store.record([PassedStop(day, "RUN", 7, ended, shown_stop_id="F00568")])
    assert store.shown_last_stops(day, day) == {(day, "RUN"): "F00568"}
    assert store.used_last_stops(day, day) == {}

    # Its tram is named late.
    store.record([PassedStop(day, "RUN", 7, ended, "082201")])

    assert store.shown_last_stops(day, day) == {(day, "RUN"): "F00568"}
    assert store.used_last_stops(day, day) == {(day, "RUN"): "082201"}


def test_next_trips_belong_to_their_day(postgres_engine: Engine) -> None:
    day, other_day = datetime.date(2026, 12, 12), datetime.date(2026, 12, 13)
    trip = NextTrip("D2632248", "D2632291", 7 * 3600 + 14 * 60)
    store = loaded(postgres_engine, replace(pull_out(day), next_trips=[trip]), pull_out(other_day))
    source = DatabaseChainSource(postgres_engine)

    assert source.next_trips(day, other_day) == {day: [trip]}

    # A day built again brings its own.
    later = replace(trip, departure_seconds=trip.departure_seconds + 60)
    store.load(
        [replace(pull_out(day), next_trips=[later])], FEED, STOPS, SHAPES, BKK, "2895.20261209", WINDOW_START, NOW
    )

    assert source.next_trips(day, other_day) == {day: [later]}


def test_the_last_stops_migration_goes_back_and_forth(postgres_engine: Engine) -> None:
    day = datetime.date(2026, 12, 12)
    upgrade(postgres_engine)
    store = DatabasePassedStops(postgres_engine)
    store.record([PassedStop(day, "RUN", 7, 1_797_056_000, "F00568")])

    migrate(postgres_engine, command.downgrade, "0009")
    upgrade(postgres_engine)

    assert store.load(day, day) == {(day, "RUN"): {7: 1_797_056_000}}
    assert store.used_last_stops(day, day) == {}


def test_passed_stops_of_old_days_are_forgotten(postgres_engine: Engine) -> None:
    upgrade(postgres_engine)
    store = DatabasePassedStops(postgres_engine)
    old, kept = datetime.date(2026, 12, 6), datetime.date(2026, 12, 7)
    store.record([PassedStop(old, "RUN", 0, 1_796_600_000), PassedStop(kept, "RUN", 0, 1_796_700_000)])

    deleted = store.prune(kept)

    assert deleted == 1
    assert list(store.load(old, kept)) == [(kept, "RUN")]


def test_the_feeds_tables_and_views_follow_their_schema_to_gtfs_schedule(postgres_engine: Engine) -> None:
    day = datetime.date(2026, 12, 9)
    store = loaded(postgres_engine, pull_out(day))
    migrate(postgres_engine, command.downgrade, "0006")
    with postgres_engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM gtfs.stop_times_txt")) == 2

    upgrade(postgres_engine)

    [chain] = DatabaseChainSource(postgres_engine).chains(day, day)
    assert [stop.stop_id for stop in chain.trips[0].stops] == ["F00001", *SEQUENCE]
    assert len(store.files(FEED_INFO)["stop_times.txt"][1]) == 2
    with postgres_engine.connect() as connection:
        schemas = connection.scalars(text("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'gtfs%' ORDER BY 1"))
        assert list(schemas) == ["gtfs_realtime", "gtfs_schedule"]


STRAIGHT = [ShapePoint(47.465755, 19.021871, 0.0), ShapePoint(47.5, 19.05, 4321.0)]
ALONG_THE_TRACKS = [
    ShapePoint(47.465755, 19.021871, 0.0),
    ShapePoint(47.47, 19.03, 800.0),
    ShapePoint(47.48, 19.04, 2100.0),
    ShapePoint(47.5, 19.05, 4500.0),
]


@pytest.mark.parametrize(("before", "after"), [(STRAIGHT, ALONG_THE_TRACKS), (ALONG_THE_TRACKS, STRAIGHT)])
def test_a_shape_drawn_again_replaces_its_stored_points(
    postgres_engine: Engine, before: list[ShapePoint], after: list[ShapePoint]
) -> None:
    # Builds 5–7 kept the old points and added only the new drawing's extra ones, which made distances go back.
    day = datetime.date(2026, 12, 8)
    upgrade(postgres_engine)
    store = FeedStore(postgres_engine)
    for points in (before, after):
        shapes = {Course(SEQUENCE): Shape("BKV_DEPOT_abc", points, [0.0, points[-1].distance])}
        store.load([pull_out(day)], FEED, STOPS, shapes, BKK, "2894.20261208", datetime.date(2026, 11, 1), NOW)

    rows = store.files(FEED_INFO)["shapes.txt"][1]

    assert [(float(row["shape_pt_lat"]), float(row["shape_dist_traveled"])) for row in rows] == [
        (point.lat, point.distance) for point in after
    ]


def test_a_shape_drawn_again_measures_the_other_days_trips_again(postgres_engine: Engine) -> None:
    first_day, second_day = datetime.date(2026, 12, 8), datetime.date(2026, 12, 9)
    upgrade(postgres_engine)
    store = FeedStore(postgres_engine)
    for day, points in ((first_day, STRAIGHT), (second_day, ALONG_THE_TRACKS)):
        shapes = {Course(SEQUENCE): Shape("BKV_DEPOT_abc", points, [0.0, points[-1].distance])}
        store.load([pull_out(day)], FEED, STOPS, shapes, BKK, "2894.20261208", datetime.date(2026, 11, 1), NOW)

    with postgres_engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT service_date, stop_index, shape_dist_traveled FROM gtfs_schedule.trip_stops "
                "ORDER BY service_date, stop_index"
            )
        ).all()

    assert [tuple(row) for row in rows] == [
        (day, stop_index, distance)
        for day in (first_day, second_day)
        for stop_index, distance in ((0, None), (1, Decimal("0.0")), (2, Decimal("4500.0")))
    ]


def migrate(engine: Engine, step, revision: str) -> None:
    with engine.begin() as connection:
        config = alembic_config()
        config.attributes["connection"] = connection
        step(config, revision)
