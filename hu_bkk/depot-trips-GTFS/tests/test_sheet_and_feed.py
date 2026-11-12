import csv
import io
import zipfile

from depot_trips_gtfs.bkv.sheet import SheetRow, build_chains
from depot_trips_gtfs.gtfs import format_clock, parse_clock, write_feed


def row(start: int, end: int, from_code: str, to_code: str, passengers: bool = True) -> SheetRow:
    return SheetRow(
        activity="FG",
        route_id="3010",
        timetable_type="K1",
        day_type="HP",
        vehicle_number="1",
        start_seconds=start,
        end_seconds=end,
        from_code=from_code,
        from_name=from_code,
        to_code=to_code,
        to_name=to_code,
        carries_passengers=passengers,
    )


def test_consecutive_runs_of_a_vehicle_form_one_chain():
    repositioning = row(100, 200, "A", "B", passengers=False)
    depot_run = row(200, 300, "B", "C")
    later_run = row(5000, 5100, "X", "Y")

    chains = build_chains([depot_run, later_run, repositioning])

    assert [[run.from_code for run in chain.rows] for chain in chains] == [["A", "B"], ["X"]]
    assert chains[0].rows_for_predictions == [repositioning, depot_run]


def test_runs_after_the_last_one_with_passengers_are_left_out_of_predictions():
    depot_run = row(100, 200, "A", "B")
    into_the_depot = row(200, 300, "B", "DEPOT", passengers=False)

    chain = build_chains([depot_run, into_the_depot])[0]

    assert chain.rows_for_predictions == [depot_run]


def test_clock_counts_past_midnight():
    assert parse_clock("24:13:00") == 24 * 3600 + 13 * 60
    assert format_clock(24 * 3600 + 13 * 60) == "24:13:00"


def test_feed_writer_fills_missing_columns(tmp_path):
    target = tmp_path / "feed.zip"

    write_feed(target, {"trips.txt": (["route_id", "trip_id", "shape_id"], [{"route_id": "3010", "trip_id": "T"}])})

    with zipfile.ZipFile(target) as archive:
        rows = list(csv.DictReader(io.TextIOWrapper(archive.open("trips.txt"), encoding="utf-8")))
    assert rows == [{"route_id": "3010", "trip_id": "T", "shape_id": ""}]
