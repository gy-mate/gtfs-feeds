"""The December sheets' new columns: paths chosen by Útv. hossz, runs published under Tev. visz., services matched
by MR száma."""

import dataclasses
import datetime
from array import array

import openpyxl
import pytest

from depot_trips_gtfs.bkv.depots import PublishingRules
from depot_trips_gtfs.bkv.schedule import _link, _published_route_id, _services_by_route_variant, chains_on_services
from depot_trips_gtfs.bkv.sheet import Chain, DepotSheet, SheetRow, read_sheet
from depot_trips_gtfs.gtfs import Stop, TramFeed, Trip, TripStops
from depot_trips_gtfs.paths import Override, PathFinder, RunEnds, TramNetwork

# A to D two ways: via B (1,000 m along the shapes) and via C (2,000 m), nearly as fast.
STOPS = {
    stop_id: Stop(stop_id, f"{stop_id} stop", lat, lon)
    for stop_id, lat, lon in (("A", 47.50, 19.00), ("B", 47.505, 19.00), ("C", 47.50, 19.01), ("D", 47.51, 19.00))
}
GATE = Stop("G", "Depot gate", 47.498, 19.00)


def trip_stops(stop_ids: tuple[str, ...], seconds: list[int], metres: list[float]) -> TripStops:
    return TripStops(stop_ids, array("i", seconds), array("i", seconds), array("d", metres))


def feed(lines: tuple[str, ...] = ("X", "Y")) -> TramFeed:
    trips = {
        "X1": (Trip("X1", "X", "S", "", "", "", ""), trip_stops(("A", "B", "D"), [0, 120, 240], [0, 500, 1000])),
        "Y1": (Trip("Y1", "Y", "S", "", "", "", ""), trip_stops(("A", "C", "D"), [0, 120, 250], [0, 1000, 2000])),
    }
    kept = {trip_id: value for trip_id, value in trips.items() if value[0].route_id in lines}

    return TramFeed(
        stops=dict(STOPS),
        routes={"X": "1", "Y": "2"},
        trips={trip_id: trip for trip_id, (trip, _) in kept.items()},
        trip_stops={trip_id: stops for trip_id, (_, stops) in kept.items()},
        service_dates={},
    )


def finder(lines: tuple[str, ...] = ("X", "Y"), overrides: dict | None = None, depot: bool = False) -> PathFinder:
    network = TramNetwork(
        feed(lines), {"DEP": "G"} if depot else {}, [GATE] if depot else [], {"G": ("A",)} if depot else {}
    )

    return PathFinder(network, overrides or {})


def test_hops_are_as_long_as_the_shapes_and_paths_their_sum() -> None:
    network = finder().network

    assert network.hop_metres("A", "B") == 500
    assert network.candidate(("A", "C", "D")).metres == 2000


def test_without_a_length_two_routes_as_fast_are_ambiguous() -> None:
    assert finder().resolve("A", "A stop", "D", "D stop", 240).status == "ambiguous"


def test_the_sheets_length_picks_the_route() -> None:
    paths = finder()

    short = paths.resolve("A", "A stop", "D", "D stop", 240, 1030)
    long = paths.resolve("A", "A stop", "D", "D stop", 240, 1960)

    assert (short.stop_ids, short.status, short.length_off) == (("A", "B", "D"), "unique", False)
    assert (long.stop_ids, long.status) == (("A", "C", "D"), "unique")


def test_a_route_no_path_fits_keeps_the_fastest_and_says_so() -> None:
    resolution = finder(lines=("X",)).resolve("A", "A stop", "D", "D stop", 240, 3000)

    assert (resolution.stop_ids, resolution.status, resolution.length_off) == (("A", "B", "D"), "length_mismatch", True)


def test_the_track_inside_a_depot_is_learned_and_counted() -> None:
    paths = finder(lines=("X",), depot=True)
    gate_to_d = paths.network.candidate(("G", "A", "B", "D")).metres
    runs = [RunEnds("DEP", "Depot", "D", "D stop", 600, round(gate_to_d + extra)) for extra in (280, 300, 320)]

    allowances = paths.learn_depot_allowances(runs)

    assert round(allowances["G"]) == 300
    resolution = paths.resolve("DEP", "Depot", "D", "D stop", 600, round(gate_to_d + 300))
    assert (resolution.status, resolution.length_off) == ("unique", False)


def test_a_pair_with_several_paths_takes_the_one_of_its_length() -> None:
    overrides = {("A", "D"): (Override(("A", "B", "D"), 1000), Override(("A", "C", "D"), 2000))}
    paths = finder(overrides=overrides)

    assert paths.resolve("A", "A stop", "D", "D stop", 240, 1990).stop_ids == ("A", "C", "D")
    assert paths.resolve("A", "A stop", "D", "D stop", 240, 1010).stop_ids == ("A", "B", "D")
    assert paths.resolve("A", "A stop", "D", "D stop", 240).stop_ids == ("A", "B", "D")


def test_a_path_from_the_paths_file_that_misfits_is_flagged() -> None:
    paths = finder(overrides={("A", "D"): (Override(("A", "B", "D")),)})

    fitting = paths.resolve("A", "A stop", "D", "D stop", 240, 1000)
    misfit = paths.resolve("A", "A stop", "D", "D stop", 240, 2000)

    assert (fitting.status, fitting.length_off) == ("override", False)
    assert (misfit.status, misfit.stop_ids, misfit.length_off) == ("override", ("A", "B", "D"), True)


def test_a_path_from_the_paths_file_skips_the_stops_the_feed_lacks_now(caplog: pytest.LogCaptureFixture) -> None:
    paths = finder(overrides={("A", "D"): (Override(("A", "GONE", "B", "D"), 1000),)})

    resolution = paths.resolve("A", "A stop", "D", "D stop", 240, 1000)

    assert (resolution.status, resolution.stop_ids) == ("override", ("A", "B", "D"))
    assert "A to D" in caplog.text and "GONE" in caplog.text


def test_a_path_from_the_paths_file_with_no_two_stops_left_is_left_to_the_network() -> None:
    paths = finder(lines=("X",), overrides={("A", "D"): (Override(("GONE", "D")),)})

    resolution = paths.resolve("A", "A stop", "D", "D stop", 240)

    assert (resolution.status, resolution.stop_ids) == ("unique", ("A", "B", "D"))


def test_a_stop_that_doesnt_exist_is_skipped_and_its_hops_joined() -> None:
    network = TramNetwork(feed(lines=("X",)), {}, [], {}, skipped_stop_ids=frozenset({"B"}))

    assert "B" not in network.graph
    assert (network.hop_metres("A", "D"), network.hop_seconds("A", "D")) == (1000, 240)


def test_a_path_settled_for_its_length_fits_it_even_where_it_is_shorter() -> None:
    # The paths file's path starts at the first stop after a depot exit without a gate: shorter than the route.
    paths = finder(overrides={("DEP", "D"): (Override(("B", "D"), 1700),)}, depot=True)

    settled = paths.resolve("DEP", "Depot", "D", "D stop", 240, 1720)
    other_route = paths.resolve("DEP", "Depot", "D", "D stop", 240, 3000)

    assert (settled.stop_ids, settled.length_off) == (("B", "D"), False)
    assert other_route.length_off


def test_runs_leave_a_depot_from_its_departure_gate_and_arrive_at_its_gate() -> None:
    departure = Stop("H", "Depot departure", 47.4985, 19.0005)
    network = TramNetwork(
        feed(lines=("X",)),
        {"DEP": "G"},
        [GATE, departure],
        {"G": ("A",), "H": ("A",)},
        depot_departure_stop_ids_by_code={"DEP": "H"},
    )
    paths = PathFinder(network, {})

    assert paths.resolve("DEP", "Depot", "D", "D stop", 600).stop_ids[0] == "H"
    assert paths.resolve("A", "A stop", "DEP", "Depot", 300).stop_ids[-1] == "G"


def test_paths_ending_before_the_gate_teach_nothing_of_the_depot() -> None:
    paths = finder(lines=("X",), overrides={("DEP", "D"): (Override(("B", "D")),)}, depot=True)

    allowances = paths.learn_depot_allowances([RunEnds("DEP", "Depot", "D", "D stop", 600, 1700)])

    assert allowances == {}


HEADER_OCTOBER = ["Visz.", "MR típ", "Nap-típ", "Forg. szám", "Tev.", "Kezd", "Végez"]
HEADER_OCTOBER += ["Kezdés helye", "Megnevezés", "Végzés helye", "Megnevezés", "Utas"]
HEADER_DECEMBER = HEADER_OCTOBER + ["MR száma", "Tev. visz.", "Tev. forgsz.", "Útv. vez.", "Útv. hossz"]


def workbook(tmp_path, header: list[str], extra: list[object]) -> SheetRow:
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["Referencia nap dátuma: 2026.12.08, Kedd"])
    sheet.append(header)
    sheet.append(
        ["3040", "A", "HC", "5", "GF", "04:01", "04:20", "003114", "Hungária", "F01379", "Mester utca", "I"] + extra
    )
    path = tmp_path / "sheet.xlsx"
    book.save(path)

    [row] = read_sheet(path).rows

    return row


def test_an_october_sheet_reads_without_the_new_columns(tmp_path) -> None:
    row = workbook(tmp_path, HEADER_OCTOBER, [])

    assert (row.timetable_number, row.run_route_id, row.route_metres) == (None, None, None)
    assert row.published_route_id == "3040"


def test_a_december_sheet_reads_the_new_columns(tmp_path) -> None:
    row = workbook(tmp_path, HEADER_DECEMBER, ["D21718", "3060", "6", "CPD7", 6453])

    assert (row.timetable_number, row.run_route_id, row.run_vehicle_number) == ("D21718", "3060", "6")
    assert (row.routing_code, row.route_metres, row.published_route_id) == ("CPD7", 6453, "3060")


def sheet_row(**fields: str | int | None) -> SheetRow:
    """A line 4 pull-in from D, with the given fields changed."""
    row = SheetRow(
        activity="FG",
        route_id="3040",
        timetable_type="A",
        day_type="HC",
        vehicle_number="5",
        start_seconds=20 * 3600,
        end_seconds=20 * 3600 + 600,
        from_code="D",
        from_name="D stop",
        to_code="DEP",
        to_name="Depot",
        carries_passengers=True,
    )

    return dataclasses.replace(row, **fields)


def test_a_run_goes_on_the_service_of_its_timetable_number() -> None:
    trips_by_line = {("D21718AHCOE-0011", "3040"): [], ("D21719AHCOE-0011", "3040"): []}

    with_number = DepotSheet(datetime.date(2026, 12, 8), [sheet_row(timetable_number="D21718")])
    without = DepotSheet(datetime.date(2026, 12, 8), [sheet_row()])

    assert _services_by_route_variant(with_number, trips_by_line) == {("3040", "AHC", "D21718"): ["D21718AHCOE-0011"]}
    assert _services_by_route_variant(without, trips_by_line) == {
        ("3040", "AHC", None): ["D21718AHCOE-0011", "D21719AHCOE-0011"]
    }


def test_a_run_is_published_under_the_line_it_runs_as_where_bkk_has_it() -> None:
    lines = TramFeed(stops={}, routes={"3040": "4", "3060": "6"}, trips={}, trip_stops={}, service_dates={})

    assert _published_route_id(sheet_row(run_route_id="3060"), lines) == "3060"
    assert _published_route_id(sheet_row(run_route_id="3999"), lines) == "3040"


def test_a_pull_in_follows_the_trip_of_the_line_it_runs_as() -> None:
    arrival = 20 * 3600
    line_4 = Trip("L4", "3040", "S", "TT_3040_5_1", "", "", "")
    line_6 = Trip("L6", "3060", "S", "TT_3040_5_2", "", "", "")
    trips_feed = TramFeed(
        stops=dict(STOPS),
        routes={"3040": "4", "3060": "6"},
        trips={"L4": line_4, "L6": line_6},
        trip_stops={
            "L4": trip_stops(("A", "D"), [arrival - 900, arrival - 120], [0, 1000]),
            "L6": trip_stops(("A", "D"), [arrival - 1200, arrival - 300], [0, 1000]),
        },
        service_dates={},
    )
    network = TramNetwork(trips_feed, {}, [], {})
    row = sheet_row(run_route_id="3060", run_vehicle_number="5")

    link = _link(Chain("FG", "3040", "5", [row]), [line_4, line_6], trips_feed, network)

    assert link is not None and link.trip_id == "L6"


PULL_OUT_END = 5 * 3600
SERVICE_1, SERVICE_2 = "D21718AHCOE-0011", "D21718AHCOE-0021"


def services_of_a_pull_out(
    first_trips: dict[str, tuple[str, str, int]], timetable_number: str = "D21718"
) -> list[tuple[str, bool]]:
    """The services vehicle 5's pull-out to D is published on, when both services sharing its timetable run on the
    day; `first_trips` holds each vehicle's first trip from D: trip_id → (service_id, Forg. szám, minutes later), and
    `timetable_number` is the sheet's MR száma for the run."""
    trips = {
        "W": (
            Trip("W", "3040", SERVICE_1, "D21718_3040_7_1", "", "", ""),
            trip_stops(("A", "B", "D"), [0, 120, 240], [0, 500, 1000]),
        )
    }
    for trip_id, (service_id, vehicle, minutes) in first_trips.items():
        start = PULL_OUT_END + minutes * 60
        trips[trip_id] = (
            Trip(trip_id, "3040", service_id, f"D21718_3040_{vehicle}_1", "", "", ""),
            trip_stops(("D", "B", "A"), [start, start + 120, start + 240], [0, 500, 1000]),
        )
    trips_feed = TramFeed(
        stops=dict(STOPS),
        routes={"3040": "4"},
        trips={trip_id: trip for trip_id, (trip, _) in trips.items()},
        trip_stops={trip_id: stops for trip_id, (_, stops) in trips.items()},
        service_dates={},
    )
    network = TramNetwork(trips_feed, {"DEP": "G"}, [GATE], {"G": ("A",)})
    pull_out = sheet_row(
        activity="GF",
        from_code="DEP",
        from_name="Depot",
        to_code="D",
        to_name="D stop",
        start_seconds=PULL_OUT_END - 600,
        end_seconds=PULL_OUT_END,
        timetable_number=timetable_number,
    )
    rules = PublishingRules(frozenset({"G"}), {}, frozenset())

    chains = chains_on_services(
        DepotSheet(datetime.date(2026, 12, 24), [pull_out]),
        trips_feed,
        network,
        PathFinder(network, {}),
        rules,
        running={SERVICE_1, SERVICE_2},
    )

    return [(chain.service_id, chain.link is not None and chain.link.same_vehicle_number) for chain in chains]


def test_a_run_goes_once_on_the_days_service_its_vehicle_is_on() -> None:
    # Both services match the run's timetable and run on the day, but only the first has vehicle 5.
    first_trips = {"V5": (SERVICE_1, "5", 1), "V6": (SERVICE_2, "6", 2)}

    assert services_of_a_pull_out(first_trips) == [(SERVICE_1, True)]


def test_a_vehicle_on_two_of_the_days_services_takes_the_run_on_the_one_it_meets_first() -> None:
    first_trips = {"V5a": (SERVICE_1, "5", 9), "V5b": (SERVICE_2, "5", 1)}

    assert services_of_a_pull_out(first_trips) == [(SERVICE_2, True)]


def test_a_run_whose_timetable_bkk_lacks_goes_on_its_lines_service_of_the_day() -> None:
    # From 11 Dec 2026 line 4/6's sheets name timetable D25651, while BKK's feed runs D27745.
    first_trips = {"V5": (SERVICE_1, "5", 1), "V6": (SERVICE_2, "6", 2)}

    assert services_of_a_pull_out(first_trips, timetable_number="D25651") == [(SERVICE_1, True)]
