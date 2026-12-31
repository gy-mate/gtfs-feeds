import pytest

from depot_trips_gtfs import overpass
from depot_trips_gtfs.observed import (
    Area,
    ObservedAlert,
    Timeline,
    fetch_osm_areas,
    find_stays,
    fit,
    legs_around_stays,
    split_at_gaps,
)

# About 100 m north per step.
STEP = 0.0009
BASE_LAT, BASE_LON = 47.5, 19.05
LAST_STOP = (BASE_LAT + 5 * STEP, BASE_LON)
DEPOT = (BASE_LAT + 8 * STEP, BASE_LON)
FIRST_STOP = (BASE_LAT + 5 * STEP, BASE_LON + 0.0001)


def timeline(samples: list[tuple[int, tuple[float, float], str]]) -> Timeline:
    result = Timeline("4001")
    for timestamp, (lat, lon), trip_id in samples:
        result.append(timestamp, lat, lon, trip_id, "3060" if trip_id else "")

    return result


def trip_ends(trip_id: str) -> tuple[tuple[float, float], tuple[float, float]] | None:
    ends = {"IN": ((BASE_LAT, BASE_LON), LAST_STOP), "OUT": (FIRST_STOP, (BASE_LAT, BASE_LON))}

    return ends.get(trip_id)


def north(steps: float) -> tuple[float, float]:
    return BASE_LAT + steps * STEP, BASE_LON


def pull_in_and_out() -> Timeline:
    """A trip to its last stop, on into the depot with the trip id lingering, a night there, and out again with the
    next trip's id set while still parked."""
    samples = [(index * 10, north(index), "IN") for index in range(6)]  # reaches the last stop at 50 s
    samples += [(60, north(6), "IN"), (70, north(7), ""), (80, DEPOT, "")]
    samples += [(80 + minute * 60, DEPOT, "") for minute in range(1, 60)]
    samples += [(3700, DEPOT, "OUT"), (3710, north(7), "OUT"), (3720, north(6), "OUT"), (3730, FIRST_STOP, "OUT")]
    samples += [(3740, north(4), "OUT")]

    return timeline(samples)


def test_a_long_stop_in_one_place_is_a_stay():
    stays = find_stays(pull_in_and_out())

    assert len(stays) == 1
    assert stays[0].first == 8
    assert stays[0].seen


def test_legs_run_from_the_last_stop_to_the_depot_and_from_the_depot_to_the_first_stop():
    vehicle = pull_in_and_out()
    legs = legs_around_stays(vehicle, find_stays(vehicle), trip_ends, max_seconds=7200)

    pull_in, pull_out = legs
    assert pull_in.into_stay and pull_in.trip_id == "IN"
    assert vehicle.timestamps[pull_in.first] == 50
    assert vehicle.timestamps[pull_in.last] == 80
    assert not pull_out.into_stay and pull_out.trip_id == "OUT"
    assert vehicle.timestamps[pull_out.last] == 3730


def test_a_vehicle_dropping_out_of_the_feed_leaves_unseen_stays():
    samples = [(0, north(0), "IN"), (10, north(5), "IN"), (20, north(7), "")]
    samples += [(4000, north(30), ""), (4010, north(31), "OUT")]
    vehicle = timeline(samples)

    dropped_out, came_back = find_stays(vehicle)

    assert dropped_out.first == 2 and not dropped_out.departure_seen and dropped_out.arrival_seen
    assert came_back.first == 3 and not came_back.arrival_seen
    legs = legs_around_stays(vehicle, [dropped_out, came_back], trip_ends, max_seconds=7200)
    assert [(leg.into_stay, leg.first, leg.last) for leg in legs] == [(True, 1, 2)]


def test_legs_longer_than_the_limit_are_left_out():
    vehicle = pull_in_and_out()

    assert legs_around_stays(vehicle, find_stays(vehicle), trip_ends, max_seconds=20) == []


def test_a_track_along_the_path_fits_it_and_a_parallel_street_does_not():
    path = [north(0), north(10)]
    along = [(lat, lon + 0.0001) for lat, lon in (north(step / 2) for step in range(21))]  # 7.5 m east
    parallel = [(lat, lon + 0.002) for lat, lon in along]  # 150 m east

    assert fit([along], path).matches
    assert fit([along], path).spanned > 0.95
    assert not fit([parallel], path).matches


def test_a_track_running_only_part_of_the_path_spans_that_part():
    result = fit([[north(step) for step in range(6)]], [north(0), north(10)])

    assert result.matches
    assert 0.45 < result.spanned < 0.55


def test_a_stretch_run_unseen_counts_neither_for_nor_against_the_path():
    seen = [(0, north(0)), (10, north(1)), (20, north(2)), (900, north(8)), (910, north(9)), (920, north(10))]
    pieces = split_at_gaps(seen, max_gap_seconds=120)

    assert len(pieces) == 2
    detour_between_the_pieces = [north(0), north(3), (BASE_LAT + 5 * STEP, BASE_LON + 0.003), north(7), north(10)]
    result = fit(pieces, detour_between_the_pieces)
    assert result.matches
    assert result.spanned < 0.6


def test_a_track_leaving_the_path_halfway_does_not_fit():
    track = [north(step) for step in range(6)] + [
        (BASE_LAT + 5 * STEP, BASE_LON + step * 0.0013) for step in range(1, 6)
    ]

    assert not fit([track], [north(0), north(10)]).matches


def test_alerts_are_active_while_seen_and_within_their_periods():
    alert = ObservedAlert(
        alert_id="a",
        header="",
        effect="NO_SERVICE",
        route_ids=frozenset(),
        stop_ids=frozenset(),
        periods=((1000, 2000), (5000, None)),
        first_seen=0,
        last_seen=8000,
    )

    assert alert.active_during(1500, 1600)
    assert not alert.active_during(2500, 3000)
    assert alert.active_during(7000, 7100)
    assert not alert.active_during(9000, 9100)


def test_an_area_contains_points_inside_it_and_within_its_buffer():
    square = Area([[north(0), north(2), (BASE_LAT + 2 * STEP, BASE_LON + 0.003), (BASE_LAT, BASE_LON + 0.003)]])

    assert square.contains(north(1))
    assert not square.contains((BASE_LAT + STEP, BASE_LON - 0.0003))  # 23 m west
    assert square.contains((BASE_LAT + STEP, BASE_LON - 0.0003), buffer_metres=30)
    assert not square.contains(north(3), buffer_metres=30)


def test_osm_areas_are_joined_from_the_open_ways_around_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    a, b, c, d = north(0), north(2), (BASE_LAT + 2 * STEP, BASE_LON + 0.003), (BASE_LAT, BASE_LON + 0.003)

    def line(*points: tuple[float, float]) -> list[dict[str, float]]:
        return [{"lat": lat, "lon": lon} for lat, lon in points]

    def outer(*points: tuple[float, float]) -> dict:
        return {"type": "way", "ref": 1, "role": "outer", "geometry": line(*points)}

    asked = []
    elements = [
        {"type": "way", "id": 1, "geometry": line(a, b, c, d, a)},
        # The second way is drawn the other way round.
        {"type": "relation", "id": 2, "members": [outer(a, b), outer(d, c, b), outer(d, a)]},
        {"type": "relation", "id": 3, "members": [outer(a, b), outer(c, d)]},
    ]
    monkeypatch.setattr(overpass, "ask", lambda statements: asked.append(statements) or elements)

    areas = fetch_osm_areas(["way/1", "relation/2", "relation/3"])

    assert asked == ["(relation(2);relation(3);way(1););out geom;"]
    assert areas.keys() == {"way/1", "relation/2"}
    assert all(area.contains((BASE_LAT + STEP, BASE_LON + 0.001)) for area in areas.values())
    assert not any(area.contains((BASE_LAT + STEP, BASE_LON - 0.001)) for area in areas.values())
    assert "relation/3" in caplog.text
