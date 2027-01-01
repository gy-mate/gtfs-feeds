import dataclasses
import datetime
import zipfile
from array import array
from pathlib import Path

import networkx
import pytest

from depot_trips_gtfs.bkv.on_tracks import TrackFitter
from depot_trips_gtfs.bkv.schedule import ChainOnService, RegularTripLink, RunTrip
from depot_trips_gtfs.bkv.sheet import Activity, Chain, SheetRow
from depot_trips_gtfs.gtfs import GtfsArchive, Stop, TramFeed, Trip, TripStops
from depot_trips_gtfs.shapes import Anchor, Course, ShapeBuilder, metres_between

# The main track runs east along latitude 47. At 19.004 a siding leaves it to the right, runs 9 m south of it and ends at
# 19.01; a loop north of it ends 55 m away. Each degree of longitude is 76 km here.
MAIN = [(47.0, 19.0), (47.0, 19.002), (47.0, 19.004), (47.0, 19.005), (47.0, 19.01), (47.0, 19.016), (47.0, 19.02)]
SIDING = [(47.0, 19.004), (46.99992, 19.005), (46.99992, 19.01)]
LOOP = [(47.0, 19.005), (47.0002, 19.0056), (47.0005, 19.006), (47.0005, 19.008)]

STOPS = {
    stop.stop_id: stop
    for stop in (
        Stop("WEST", "West", 47.0, 19.001),
        Stop("SIDING", "Terminus", 46.99992, 19.008),
        Stop("MAIN", "Terminus", 47.0, 19.0082),
        Stop("FURTHER", "Terminus", 47.0, 19.0088),
        Stop("LOOP", "Terminus", 47.0005, 19.008),
        # Nearer the siding, but beside both tracks.
        Stop("BETWEEN", "Terminus", 46.99995, 19.008),
        Stop("JUNCTION", "Junction", 47.0, 19.003),
        Stop("JUNCTION, NORTH", "Junction", 47.0005, 19.0035),
        Stop("JUNCTION, BESIDE", "Junction", 47.00005, 19.0035),
        Stop("EAST", "East", 47.0, 19.018),
    )
}
REGULAR_TRIPS = {
    "MAIN → EAST": ("MAIN", "EAST"),
    "EAST → MAIN": ("EAST", "MAIN"),
    "FURTHER → EAST": ("FURTHER", "EAST"),
}


def _builder(tmp_path: Path, hints: dict | None = None, **more_trips: tuple[str, ...]) -> ShapeBuilder:
    archive = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("shapes.txt", "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n")

    nothing = array("d", [float("nan")] * 9)
    trips = REGULAR_TRIPS | more_trips
    feed = TramFeed(
        stops=STOPS,
        routes={"R": "4"},
        trips={trip_id: Trip(trip_id, "R", "SERVICE", "", "", "", "") for trip_id in trips},
        trip_stops={
            trip_id: TripStops(stop_ids, array("i", [0, 60, 120]), array("i", [0, 60, 120]), nothing)
            for trip_id, stop_ids in trips.items()
        },
        service_dates={},
    )
    builder = ShapeBuilder(GtfsArchive(archive), feed, STOPS, osm_area_relation=0, hints=hints)
    tracks = networkx.Graph(elements={})
    for line in (MAIN, SIDING, LOOP):
        for a, b in zip(line, line[1:], strict=False):
            tracks.add_edge(a, b, metres=metres_between(*a, *b))
    builder._osm_tracks = tracks

    return builder


def _run(stop_ids: tuple[str, ...], activity: Activity = "GF", **changed: object) -> RunTrip:
    row = SheetRow(activity, "3040", "K1", "HP", "1", 0, 600, stop_ids[0], "", stop_ids[-1], "", True)
    run = RunTrip("RUN", row, stop_ids, tuple(range(0, 100 * len(stop_ids), 100)), 0, len(stop_ids) - 1)

    return dataclasses.replace(run, **changed)


def _fitted(builder: ShapeBuilder, run: RunTrip, regular_trip: str | None = None, platform: str = "MAIN") -> RunTrip:
    """The run as fitted, where the vehicle's regular trip starts or ends at the platform."""
    link = RegularTripLink(regular_trip, platform, 700, True) if regular_trip else None
    chain = ChainOnService("SERVICE", Chain(run.row.activity, "3040", "1", [run.row]), link, [run])

    TrackFitter(builder, builder.feed, STOPS).fit([chain])

    return chain.trips[0]


def test_a_platform_the_tram_doesnt_pass_is_left_out_and_the_other_times_stay(tmp_path: Path) -> None:
    run = _run(("WEST", "JUNCTION", "JUNCTION, NORTH", "MAIN"))

    fitted = _fitted(_builder(tmp_path), run)

    assert fitted.stop_ids == ("WEST", "JUNCTION", "MAIN")
    assert fitted.times == (0, 100, 300)
    assert (fitted.published_from, fitted.published_to) == (0, 2)


@pytest.mark.parametrize(
    ("published", "left"),
    [((0, 4), (0, 3)), ((1, 4), (1, 3)), ((3, 4), (2, 3)), ((0, 1), (0, 1)), ((None, None), (None, None))],
)
def test_leaving_out_a_stop_keeps_the_others_published(published: tuple, left: tuple) -> None:
    run = _run(("WEST", "JUNCTION", "JUNCTION, NORTH", "MAIN", "EAST"))
    run = dataclasses.replace(run, published_from=published[0], published_to=published[1])

    shorter = run.without_stop(2)

    assert (shorter.published_from, shorter.published_to) == left


def test_a_platform_on_the_trams_way_stays(tmp_path: Path) -> None:
    stop_ids = ("WEST", "JUNCTION", "JUNCTION, BESIDE", "MAIN")

    assert _fitted(_builder(tmp_path), _run(stop_ids)).stop_ids == stop_ids


def test_platforms_a_regular_trip_joins_stay(tmp_path: Path) -> None:
    stop_ids = ("WEST", "JUNCTION", "JUNCTION, NORTH", "MAIN")
    builder = _builder(tmp_path, JOINED=("JUNCTION", "JUNCTION, NORTH", "MAIN"))

    assert _fitted(builder, _run(stop_ids)).stop_ids == stop_ids


def test_a_platform_whose_tracks_are_chosen_stays(tmp_path: Path) -> None:
    stop_ids = ("WEST", "JUNCTION", "JUNCTION, NORTH", "MAIN")
    chosen = {("JUNCTION, NORTH", "MAIN"): (Anchor("node/1", datetime.datetime.now(datetime.UTC)),)}

    assert _fitted(_builder(tmp_path, chosen), _run(stop_ids)).stop_ids == stop_ids


def test_a_pull_out_ends_at_the_regular_trips_platform_where_its_own_is_on_another_track(tmp_path: Path) -> None:
    fitted = _fitted(_builder(tmp_path), _run(("WEST", "SIDING")), "MAIN → EAST")

    assert fitted.course == Course(("WEST", "MAIN"), goes_on_to="EAST")


def test_a_pull_in_starts_at_the_regular_trips_platform_where_its_own_is_on_another_track(tmp_path: Path) -> None:
    fitted = _fitted(_builder(tmp_path), _run(("SIDING", "WEST"), "FG"), "EAST → MAIN")

    assert fitted.course == Course(("MAIN", "WEST"), comes_from="EAST")


def test_a_platform_at_the_track_stays_though_the_regular_trip_uses_the_next(tmp_path: Path) -> None:
    fitted = _fitted(_builder(tmp_path), _run(("WEST", "MAIN")), "FURTHER → EAST", "FURTHER")

    assert fitted.course == Course(("WEST", "MAIN"), goes_on_to="EAST")


def test_the_way_past_a_terminus_loop_says_nothing_of_the_runs_end(tmp_path: Path) -> None:
    run = _run(("WEST", "LOOP"))

    assert _fitted(_builder(tmp_path), run, "MAIN → EAST") == run


def test_a_run_without_a_regular_trip_stays(tmp_path: Path) -> None:
    run = _run(("WEST", "SIDING"))

    assert _fitted(_builder(tmp_path), run) == run


def test_an_end_the_paths_file_gives_stays(tmp_path: Path) -> None:
    run = _run(("WEST", "SIDING"), path_decided=True)

    assert _fitted(_builder(tmp_path), run, "MAIN → EAST") == run


def test_a_run_turning_within_one_stop_stays(tmp_path: Path) -> None:
    run = _run(("SIDING",))

    assert _fitted(_builder(tmp_path), run, "MAIN → EAST") == run


def test_runs_with_the_same_stops_have_shapes_of_their_own_where_they_end_on_different_tracks(tmp_path: Path) -> None:
    ending, going_on = Course(("WEST", "BETWEEN")), Course(("WEST", "BETWEEN"), goes_on_to="EAST")

    shapes = _builder(tmp_path).build([ending, going_on], "X_")

    along_the_siding, along_the_main_track = (
        [(point.lat, point.lon) for point in shapes[course].points] for course in (ending, going_on)
    )
    beside = pytest.approx(19.008)
    assert along_the_siding[-3:] == [SIDING[1], (pytest.approx(46.99992), beside), (46.99995, 19.008)]
    assert along_the_main_track[-3:] == [MAIN[3], (pytest.approx(47.0), beside), (46.99995, 19.008)]
    assert shapes[ending].shape_id != shapes[going_on].shape_id


def test_a_pull_ins_shape_starts_on_the_track_it_comes_by(tmp_path: Path) -> None:
    course = Course(("BETWEEN", "WEST"), comes_from="EAST")

    points = [(point.lat, point.lon) for point in _builder(tmp_path).build([course], "X_")[course].points]

    assert points[:3] == [(46.99995, 19.008), (pytest.approx(47.0), pytest.approx(19.008)), MAIN[3]]


def test_a_shape_keeps_its_id_where_the_stop_beyond_doesnt_change_its_track(tmp_path: Path) -> None:
    alone, going_on = Course(("WEST", "MAIN")), Course(("WEST", "MAIN"), goes_on_to="EAST")

    shapes = _builder(tmp_path).build([alone, going_on], "X_")

    assert shapes[alone] == shapes[going_on]
