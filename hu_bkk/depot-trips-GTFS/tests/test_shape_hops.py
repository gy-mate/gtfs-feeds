import datetime
import re
import zipfile
from array import array
from pathlib import Path

import networkx
import pytest

from depot_trips_gtfs import overpass
from depot_trips_gtfs.bkv.path_overrides import load_shape_hops
from depot_trips_gtfs.gtfs import GtfsArchive, Stop, TramFeed, Trip, TripStops
from depot_trips_gtfs.shapes import Anchor, Course, MissingOsmElementError, ShapeBuilder, metres_between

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
CHOSEN = datetime.datetime(2026, 12, 3, 21, 18, 55, tzinfo=datetime.timezone(datetime.timedelta(hours=1)))


def _tracks(*more: list[tuple[float, float]]) -> networkx.Graph:
    straight = [(47.0, 19.0), (47.0, 19.001), (47.0, 19.002), (47.0, 19.003), (47.0, 19.004)]

    return _graph(straight, [(47.0, 19.001), *LOOP, (47.0, 19.003)], *more)


def _graph(*lines: list[tuple[float, float]]) -> networkx.Graph:
    tracks = networkx.Graph()
    for line in lines:
        for a, b in zip(line, line[1:], strict=False):
            tracks.add_edge(a, b, metres=metres_between(*a, *b))

    return tracks


def _builder(
    tmp_path: Path, hints: dict, elements: dict[str, tuple[tuple[float, float], ...]] | None = None
) -> ShapeBuilder:
    """A builder whose feed has one regular trip from A to B, its shape straight along the track, and whose tracks
    have these OSM elements."""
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
    builder._osm_tracks.graph["elements"] = dict(elements or {})

    return builder


def _overpass_answers(
    monkeypatch: pytest.MonkeyPatch, answer: list[dict]
) -> list[tuple[str, datetime.datetime | None]]:
    """Overpass answers every query with these elements; what it is asked is added to the list returned."""
    asked: list[tuple[str, datetime.datetime | None]] = []

    def ask(statements: str, as_of: datetime.datetime | None = None) -> list[dict]:
        asked.append((statements, as_of))

        return answer

    monkeypatch.setattr(overpass, "ask", ask)

    return asked


def _points(builder: ShapeBuilder, sequence: tuple[str, ...] = ("A", "B")) -> list[tuple[float, float]]:
    course = Course(sequence)
    shape = builder.build([course], "X_")[course]

    return [(point.lat, point.lon) for point in shape.points]


def test_a_hop_without_a_hint_follows_the_regular_trips_shape(tmp_path: Path) -> None:
    assert _points(_builder(tmp_path, {})) == [(47.0, 19.0), (47.0, 19.004)]


def test_a_hinted_hop_runs_along_the_way_between_the_tracks_to_and_from_it(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", CHOSEN),)}, {"way/1": LOOP})

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_the_tracks_are_read_as_of_the_date_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    builder = _builder(tmp_path, {})
    builder._osm_tracks = None
    builder.osm_area_relation = 37244
    builder.tracks_as_of = datetime.datetime(2026, 12, 7, 2, 20, tzinfo=datetime.UTC)
    asked = _overpass_answers(monkeypatch, [])

    builder._tracks()

    [(statements, as_of)] = asked
    assert statements.startswith("area(3600037244)->.area;way[railway=tram](area.area);")
    assert as_of == builder.tracks_as_of


def test_elements_the_tracks_lack_are_taken_as_of_the_time_they_were_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hints = {("A", "B"): (Anchor("way/1", CHOSEN), Anchor("node/7", CHOSEN), Anchor("node/8", CHOSEN))}
    builder = _builder(tmp_path, hints, {"node/8": ((47.0, 19.003),)})
    loop_nodes = [
        {"type": "node", "id": number, "lat": lat, "lon": lon} for number, (lat, lon) in enumerate(LOOP, start=5)
    ]
    asked = _overpass_answers(monkeypatch, [{"type": "way", "id": 1, "nodes": [5, 6, 7]}, *loop_nodes])

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]
    assert asked == [("(node(7);way(1););(._;>;);out body;", CHOSEN)]
    assert "OSM's tram tracks lack node/7, way/1; using them as of 2026-12-03 21:18:55+01:00" in caplog.text


def test_an_element_osm_didnt_have_when_it_was_chosen_fails_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("node/7", CHOSEN), Anchor("way/99", CHOSEN))}, {})
    _overpass_answers(monkeypatch, [{"type": "node", "id": 7, "lat": 47.0, "lon": 19.002}])

    with pytest.raises(MissingOsmElementError, match="no way/99 at 2026-12-03 21:18:55"):
        _points(builder)


def test_a_way_entered_from_its_far_end_is_run_backwards(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("way/1", CHOSEN),)}, {"way/1": tuple(reversed(LOOP))})

    assert _points(builder) == [(47.0, 19.0), (47.0, 19.001), *LOOP, (47.0, 19.003), (47.0, 19.004)]


def test_a_hinted_node_is_passed(tmp_path: Path) -> None:
    builder = _builder(tmp_path, {("A", "B"): (Anchor("node/1", CHOSEN),)}, {"node/1": LOOP[1:2]})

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
    builder = _builder(tmp_path, {("A", "D"): (Anchor("node/1", CHOSEN),)})
    builder._osm_tracks = _tracks([SWITCH, SIDING_END], [(47.0, 19.001), *CURVE, SIDING_END])
    builder._osm_tracks.graph["elements"] = {"node/1": (SWITCH,)}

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


@pytest.mark.parametrize("chosen", ["  chosen: 2026-12-03\n", "  chosen: 2026-12-03T21:18:55\n", ""])
def test_a_hop_whose_chosen_time_isnt_exact_fails_naming_it(tmp_path: Path, chosen: str) -> None:
    path = tmp_path / "shape_hops.yaml"
    path.write_text(f"- from: '008864'\n  to: F01905\n{chosen}  via:\n  - element: node/1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="008864 → F01905 must be a time with its UTC offset"):
        load_shape_hops(path)


def test_shape_hops_are_read_with_the_time_they_were_chosen(tmp_path: Path) -> None:
    path = tmp_path / "shape_hops.yaml"
    path.write_text(
        "- note: Example\n  from: '008864'\n  to: F01905\n  chosen: 2026-12-03T21:18:55+01:00\n  via:\n"
        "  - element: node/1\n  - element: way/10\n",
        encoding="utf-8",
    )

    assert load_shape_hops(path) == {("008864", "F01905"): (Anchor("node/1", CHOSEN), Anchor("way/10", CHOSEN))}


def test_every_committed_shape_hop_names_osm_nodes_and_ways() -> None:
    anchors = [anchor for hop in load_shape_hops().values() for anchor in hop]

    assert anchors
    assert all(re.fullmatch(r"(node|way)/\d+", anchor.element) for anchor in anchors)
