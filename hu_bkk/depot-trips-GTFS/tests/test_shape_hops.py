import zipfile
from array import array
from pathlib import Path

import networkx
import osmium
import osmium.osm.mutable
import pytest

from depot_trips_gtfs.bkv.path_overrides import UnresolvedShapeHopError, load_shape_hops
from depot_trips_gtfs.bkv.resolve_shape_hops import MissingOsmElementError, resolve_shape_hops
from depot_trips_gtfs.gtfs import GtfsArchive, Stop, TramFeed, Trip, TripStops
from depot_trips_gtfs.shapes import Anchor, ShapeBuilder, metres_between

# Two stops on a straight track, with a loop north of it between 19.001 and 19.003; C stands just before B's end of
# the track, and D on a siding that leaves the track at 19.003, back towards A.
STOPS = {
    "A": Stop("A", "West", 47.0, 19.0),
    "B": Stop("B", "East", 47.0, 19.004),
    "C": Stop("C", "Near east", 47.0, 19.0037),
    "D": Stop("D", "Siding", 46.9999, 19.0027),
}
LOOP = ((47.0002, 19.0014), (47.0003, 19.002), (47.0002, 19.0026))
SWITCH, SIDING_END = (47.0, 19.003), (46.9999, 19.0027)
# A longer way to the siding's end, without turning back at the switch.
CURVE = ((46.9996, 19.0016), (46.9992, 19.0019), (46.9991, 19.0022), (46.9991, 19.0024), (46.9992, 19.0026))
HEADER = "# Pinned to an extract.\n\n"


def _tracks(*more: list[tuple[float, float]]) -> networkx.Graph:
    straight = [(47.0, 19.0), (47.0, 19.001), (47.0, 19.002), (47.0, 19.003), (47.0, 19.004)]

    return _graph(straight, [(47.0, 19.001), *LOOP, (47.0, 19.003)], *more)


def _graph(*lines: list[tuple[float, float]]) -> networkx.Graph:
    tracks = networkx.Graph()
    for line in lines:
        for a, b in zip(line, line[1:], strict=False):
            tracks.add_edge(a, b, metres=metres_between(*a, *b))

    return tracks


def _builder(tmp_path: Path, hints: dict) -> ShapeBuilder:
    """A builder whose feed has one regular trip from A to B, its shape straight along the track."""
    archive = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(
            "shapes.txt",
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n"
            "S,47.0,19.0,1,0\nS,47.0,19.004,2,303.3\n",
        )
    feed = TramFeed(
        stops=STOPS,
        routes={"R": "1"},
        trips={"T": Trip("T", "R", "SVC", "", "S", "", "")},
        trip_stops={"T": TripStops(("A", "B"), array("i", [0, 60]), array("i", [0, 60]), array("d", [0, 303.3]))},
        service_dates={},
    )
    builder = ShapeBuilder(GtfsArchive(archive), feed, STOPS, osm_area_relation=0, hints=hints)
    builder._osm_tracks = _tracks()

    return builder


def _points(builder: ShapeBuilder, sequence: tuple[str, ...] = ("A", "B")) -> list[tuple[float, float]]:
    shape = builder.build([sequence], "X_")[sequence]

    return [(point.lat, point.lon) for point in shape.points]


def test_a_hop_without_a_hint_follows_the_regular_trips_shape(tmp_path: Path) -> None:
    assert _points(_builder(tmp_path, {})) == [(47.0, 19.0), (47.0, 19.004)]


def test_a_hinted_hop_runs_along_the_way_between_the_tracks_to_and_from_it(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", LOOP),)})

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_a_hinted_element_is_run_along_where_osm_has_it_now(tmp_path: Path) -> None:
    before = tuple((lat - 0.00001, lon) for lat, lon in LOOP)
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", before),)})
    assert builder._osm_tracks is not None
    builder._osm_tracks.graph["elements"] = {"way/1": LOOP}

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_a_hinted_element_osm_no_longer_has_keeps_its_stored_points(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", LOOP),)})
    assert builder._osm_tracks is not None
    builder._osm_tracks.graph["elements"] = {"way/2": LOOP[:1]}

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]
    assert "way/1" in caplog.text


def test_a_way_entered_from_its_far_end_is_run_backwards(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", tuple(reversed(LOOP))),)})

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_a_hinted_node_is_passed(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("node/1", LOOP[1:2]),)})

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_a_track_route_stops_at_a_stop_short_of_the_nearest_track_node(tmp_path: Path) -> None:
    points = _points(_builder(tmp_path, {}), ("A", "C"))

    assert points[-2:] == [(47.0, 19.003), (47.0, 19.0037)]


def test_a_stop_beside_the_track_is_joined_at_a_right_angle_from_both_sides(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {})
    builder.stops = {**STOPS, "M": Stop("M", "Beside", 46.99995, 19.0005)}
    builder._osm_tracks = _graph([(47.0, 19.0), (47.0, 19.004)])
    beside = (pytest.approx(47.0), pytest.approx(19.0005))

    assert _points(builder, ("A", "M", "B")) == [(47.0, 19.0), beside, (46.99995, 19.0005), beside, (47.0, 19.004)]


def test_the_operators_shape_starting_at_a_stop_off_the_track_is_led_along_it(tmp_path: Path) -> None:
    # The feed's shape goes straight from A to B, 6 m apart from the track at both ends.
    builder = _builder(tmp_path, {})
    builder._osm_tracks = _graph([(47.00005, 18.999), (47.00005, 19.005)])

    assert _points(builder) == [
        (47.0, 19.0),
        (pytest.approx(47.00005), pytest.approx(19.0)),
        (pytest.approx(47.00005), pytest.approx(19.004)),
        (47.0, 19.004),
    ]


def test_a_shape_repeating_its_stops_point_is_led_along_the_track_too(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {})
    builder._osm_tracks = _graph([(47.00005, 18.999), (47.00005, 19.005)])
    start, end = (47.0, 19.0), (47.0, 19.004)

    piece = builder._with_stops_beside_track([start, start, end])

    assert piece == [
        start,
        (pytest.approx(47.00005), pytest.approx(19.0)),
        (pytest.approx(47.00005), pytest.approx(19.004)),
        end,
    ]


def test_a_track_route_turns_back_at_a_switch_where_there_is_no_other_way(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {})
    builder._osm_tracks = _tracks([SWITCH, SIDING_END])

    assert _points(builder, ("A", "D")) == [(47.0, 19.0), (47.0, 19.001), (47.0, 19.002), SWITCH, SIDING_END]


def test_a_track_route_goes_the_longer_way_rather_than_turn_back(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {})
    builder._osm_tracks = _tracks([SWITCH, SIDING_END], [(47.0, 19.001), *CURVE, SIDING_END])

    assert _points(builder, ("A", "D")) == [(47.0, 19.0), (47.0, 19.001), *CURVE, SIDING_END]


def test_a_tram_turns_back_at_an_anchor(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "D"): (Anchor("node/1", (SWITCH,)),)})
    builder._osm_tracks = _tracks([SWITCH, SIDING_END], [(47.0, 19.001), *CURVE, SIDING_END])

    assert _points(builder, ("A", "D")) == [(47.0, 19.0), (47.0, 19.001), (47.0, 19.002), SWITCH, SIDING_END]


def test_a_track_route_never_turns_onto_a_crossing_track(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {})
    builder.stops = {**STOPS, "X": Stop("X", "Across", 47.0009, 19.002)}
    builder._osm_tracks = _tracks([(46.9991, 19.002), (47.0, 19.002), (47.0009, 19.002)])

    assert _points(builder, ("A", "X")) == [(47.0, 19.0), (47.0009, 19.002)]


@pytest.mark.parametrize("crossing", [True, False])
def test_tracks_meeting_at_a_flat_angle_are_changed_only_where_they_dont_cross(tmp_path: Path, crossing: bool) -> None:
    builder = _builder(tmp_path, {})
    flat_track = [(46.9998, 19.001), (47.0, 19.002), (47.0002, 19.003)]
    builder.stops = {**STOPS, "X": Stop("X", "Across", *flat_track[-1])}
    builder._osm_tracks = _graph([(47.0, 19.0), (47.0, 19.001), (47.0, 19.002), (47.0, 19.004)], flat_track)
    builder._osm_tracks.nodes[(47.0, 19.002)]["crossing"] = crossing

    turning = [(47.0, 19.0), (47.0, 19.001), *flat_track[1:]]

    assert _points(builder, ("A", "X")) == ([(47.0, 19.0), flat_track[-1]] if crossing else turning)


def test_a_track_route_keeps_to_the_right_hand_track(tmp_path: Path) -> None:
    north, south = 47.00004, 47.0
    builder = _builder(tmp_path, {})
    builder.stops = {"W": Stop("W", "West", north, 19.0), "E": Stop("E", "East", north, 19.02)}
    builder._osm_tracks = _graph(
        [(north, 19.0), (north, 19.001), (north, 19.019), (north, 19.02)],
        [(south, 19.0), (south, 19.0012), (south, 19.0188), (south, 19.02)],
        [(north, 19.001), (south, 19.0012)],
        [(south, 19.0188), (north, 19.019)],
    )

    over_the_south_track = [(north, 19.0), (north, 19.001), (south, 19.0012), (south, 19.0188), (north, 19.019)]

    assert _points(builder, ("W", "E")) == [*over_the_south_track, (north, 19.02)]
    assert _points(builder, ("E", "W")) == [(north, 19.02), (north, 19.019), (north, 19.001), (north, 19.0)]


def test_shape_hops_are_read_with_their_points(tmp_path: Path) -> None:
    path = tmp_path / "shape_hops.yaml"
    path.write_text(
        "- note: Example\n  from: '008864'\n  to: F01905\n  via:\n"
        "  - element: node/1\n    points:\n    - [47.1, 19.1]\n"
        "  - element: way/10\n    points:\n    - [47.2, 19.2]\n    - [47.3, 19.3]\n",
        encoding="utf-8",
    )

    assert load_shape_hops(path) == {
        ("008864", "F01905"): (Anchor("node/1", ((47.1, 19.1),)), Anchor("way/10", ((47.2, 19.2), (47.3, 19.3))))
    }


def test_an_element_without_points_fails_naming_it(tmp_path: Path) -> None:
    path = tmp_path / "shape_hops.yaml"
    path.write_text("- from: A\n  to: B\n  via:\n  - element: way/10\n", encoding="utf-8")

    with pytest.raises(UnresolvedShapeHopError, match="way/10"):
        load_shape_hops(path)


def _extract(tmp_path: Path) -> Path:
    pbf = tmp_path / "extract.osm.pbf"
    with osmium.SimpleWriter(pbf) as writer:
        for node_id, (lat, lon) in {1: (47.1, 19.1), 2: (47.2, 19.2), 3: (47.3, 19.3)}.items():
            writer.add_node(osmium.osm.mutable.Node(id=node_id, location=(lon, lat)))
        writer.add_way(osmium.osm.mutable.Way(id=10, nodes=[3, 2]))

    return pbf


def test_resolving_writes_the_points_of_nodes_and_ways_in_order_and_keeps_the_header(tmp_path: Path) -> None:
    path = tmp_path / "shape_hops.yaml"
    path.write_text(
        HEADER + "- note: Example\n  from: '008864'\n  to: B\n  via:\n  - element: node/1\n  - element: way/10\n",
        encoding="utf-8",
    )

    resolve_shape_hops(_extract(tmp_path), path)

    assert path.read_text(encoding="utf-8").startswith(HEADER + '- note: Example\n  from: "008864"\n  to: B\n')
    assert load_shape_hops(path) == {
        ("008864", "B"): (Anchor("node/1", ((47.1, 19.1),)), Anchor("way/10", ((47.3, 19.3), (47.2, 19.2))))
    }


def test_every_committed_shape_hop_is_resolved() -> None:
    assert all(load_shape_hops().values())


def test_resolving_fails_on_an_element_missing_from_the_extract(tmp_path: Path) -> None:
    path = tmp_path / "shape_hops.yaml"
    original = "- from: A\n  to: B\n  via:\n  - element: way/99\n"
    path.write_text(original, encoding="utf-8")

    with pytest.raises(MissingOsmElementError, match="way/99"):
        resolve_shape_hops(_extract(tmp_path), path)

    assert path.read_text(encoding="utf-8") == original
