"""Pull-outs whose last stop is chosen by where the trams at the terminus stand."""

import datetime
from array import array
from zoneinfo import ZoneInfo

import pytest
from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs.bkv.last_stops import BECSI_UT
from depot_trips_gtfs.bkv.schedule import next_trips
from depot_trips_gtfs.gtfs import TramFeed, Trip, TripStops
from depot_trips_gtfs.realtime.geometry import LastStopChoice, Platform
from depot_trips_gtfs.realtime.predict import (
    IndexChain,
    IndexLink,
    IndexStop,
    IndexTrip,
    NextTrip,
    OperatorFeeds,
    OperatorVehicle,
    PassedStop,
    Predictor,
    Refresh,
    read_operator_feeds,
)

DAY = datetime.date(2026, 12, 12)
MIDNIGHT = int(datetime.datetime.combine(DAY, datetime.time(), ZoneInfo("Europe/Budapest")).timestamp())
NO_DATA = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.NO_DATA


def at(clock: str) -> int:
    hours, minutes = clock.split(":")

    return MIDNIGHT + int(hours) * 3600 + int(minutes) * 60


def seconds(clock: str) -> int:
    return at(clock) - MIDNIGHT


# A pull-out due at USUAL at 7:06, whose regular trip leaves at 7:16. OTHER's track is 75 m east of USUAL's.
TERMINUS = LastStopChoice(
    usual=Platform("USUAL", (((47.5190, 19.0), (47.5205, 19.0)),)),
    other=Platform("OTHER", (((47.5190, 19.001), (47.5205, 19.001)),)),
)
PULL_OUT = IndexChain(
    service_id="S",
    dates=frozenset({DAY}),
    activity="GF",
    route_id="3410",
    link=IndexLink("REGULAR", "OTHER", seconds("7:16")),
    trips=(
        IndexTrip(
            "DEPOT",
            1,
            2,
            (
                IndexStop("GATE", 47.50, 19.0, seconds("6:55")),
                IndexStop("A", 47.51, 19.0, seconds("7:00")),
                IndexStop("USUAL", 47.52, 19.0, seconds("7:06")),
            ),
        ),
    ),
)
# Another tram's pull-in, after its trip LAST.
PULL_IN = IndexChain(
    service_id="S",
    dates=frozenset({DAY}),
    activity="FG",
    route_id="3170",
    link=IndexLink("LAST", "OTHER", seconds("7:01")),
    trips=(
        IndexTrip(
            "PULL_IN",
            0,
            1,
            (
                IndexStop("OTHER", 47.52, 19.001, seconds("7:09")),
                IndexStop("A", 47.51, 19.0, seconds("7:15")),
            ),
        ),
    ),
)
# Another tram's trip ARRIVING ends at the terminus, and its block goes on with NEXT at 7:14.
NEXT_TRIPS = {DAY: [NextTrip("ARRIVING", "NEXT", seconds("7:14"))]}


def tram(trip_id: str, lon: float = 19.0, lat: float = 47.5198, vehicle_id: str = "583", stopped_at: str = ""):
    return OperatorVehicle(vehicle_id, "", trip_id, lat, lon, stopped_at=stopped_at)


def refreshed(now: str, *vehicles: OperatorVehicle, **operator) -> Refresh:
    feeds = OperatorFeeds(
        last_stop_arrival={},
        vehicle_of_trip={vehicle.trip_id: vehicle.vehicle_id for vehicle in vehicles if vehicle.trip_id},
        vehicles={vehicle.vehicle_id: vehicle for vehicle in vehicles},
        **operator,
    )
    predictor = Predictor([PULL_OUT, PULL_IN], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])

    return predictor.trip_updates(feeds, at(now))


def depot_update(refresh: Refresh):
    """The pull-out's update, if it has one."""
    updates = [entity.trip_update for entity in refresh.message.entity if entity.trip_update.trip.trip_id == "DEPOT"]

    return updates[0] if updates else None


def last_stop(refresh: Refresh) -> str:
    """The stop the pull-out ends at by its update; the scheduled one where it has none."""
    update = depot_update(refresh)
    if update is None:
        return "USUAL"

    last = update.stop_time_update[-1]

    return last.stop_time_properties.assigned_stop_id or last.stop_id


def test_a_tram_that_stays_past_the_arrival_sends_the_pull_out_to_the_other_stop() -> None:
    update = depot_update(refreshed("7:02", tram("ARRIVING")))

    # No times are made up: the update holds only the changed stop, by its place among the published stops.
    [stop] = update.stop_time_update
    assert (stop.stop_sequence, stop.stop_time_properties.assigned_stop_id) == (2, "OTHER")
    assert stop.schedule_relationship == NO_DATA
    assert not (stop.HasField("stop_id") or stop.HasField("arrival") or stop.HasField("departure"))
    assert not (update.HasField("delay") or update.HasField("vehicle"))


@pytest.mark.parametrize(
    ("trip_id", "departures", "stop_id"),
    [
        pytest.param("ARRIVING", {}, "OTHER", id="the next trip's timetable"),
        pytest.param("ARRIVING", {"NEXT": at("7:05")}, "USUAL", id="the next trip's expected departure"),
        pytest.param("NEXT", {}, "OTHER", id="named for its next trip, by the timetable"),
        pytest.param("NEXT", {"NEXT": at("7:20")}, "OTHER", id="named for its next trip, late"),
        pytest.param("NEXT", {"NEXT": at("7:06")}, "USUAL", id="leaving as the pull-out arrives"),
        pytest.param("LAST", {}, "OTHER", id="on its block's last trip, until its pull-in at 7:09"),
        pytest.param("", {}, "USUAL", id="without a trip"),
        pytest.param("ELSEWHERE", {"ELSEWHERE": at("7:30")}, "USUAL", id="on a trip that doesn't turn here"),
    ],
)
def test_the_stop_is_occupied_until_the_trams_next_departure(trip_id: str, departures: dict, stop_id: str) -> None:
    assert last_stop(refreshed("7:02", tram(trip_id), first_departure=departures)) == stop_id


def test_a_tram_past_its_departure_occupies_the_stop_only_once_the_pull_out_is_due() -> None:
    late = {"NEXT": at("7:01")}

    assert last_stop(refreshed("7:05", tram("ARRIVING"), first_departure=late)) == "USUAL"
    assert last_stop(refreshed("7:06", tram("ARRIVING"), first_departure=late)) == "OTHER"
    assert last_stop(refreshed("7:20", tram("ARRIVING"))) == "OTHER"


def test_a_tram_between_two_trips_still_occupies_the_stop() -> None:
    # BKK names it for no trip for a minute; its TripUpdates still do for the one it came with.
    feeds = OperatorFeeds({}, {"ARRIVING": "583"}, {"583": tram("")})
    predictor = Predictor([PULL_OUT], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])

    assert last_stop(predictor.trip_updates(feeds, at("7:02"))) == "OTHER"
    # Past its next departure, it may be any tram, the pull-out's own included.
    assert last_stop(predictor.trip_updates(feeds, at("7:15"))) == "USUAL"


def test_a_tram_rolling_through_ends_its_run() -> None:
    """A run without a layover: on Sunday 13 December, line 17's 4907 was named at 082201 and left at once. Its run
    stayed open, and was sent to F00568 when another tram came."""
    rolling = tram("REGULAR", lat=47.5192, vehicle_id="4907")

    refresh = refreshed("7:07", rolling)

    assert PassedStop(DAY, "DEPOT", 2, at("7:07"), "USUAL") in refresh.newly_passed
    assert last_stop(refresh) == "USUAL"


def test_trams_elsewhere_dont_occupy_the_stop() -> None:
    at_the_other, on_its_way = tram("ARRIVING", lon=19.001), tram("ARRIVING", lat=47.5150)

    assert last_stop(refreshed("7:02", at_the_other)) == "USUAL"
    assert last_stop(refreshed("7:02", on_its_way)) == "USUAL"


def test_the_stop_is_judged_at_the_predicted_arrival() -> None:
    own = tram("REGULAR", lat=47.505, vehicle_id="4938")
    # Halfway to A, due there at 6:57:30.
    in_time, ten_minutes_late = refreshed("6:58", own, tram("ARRIVING")), refreshed("7:08", own, tram("ARRIVING"))

    update = depot_update(in_time)
    assert last_stop(in_time) == "OTHER"
    assert [stop.stop_id for stop in update.stop_time_update] == ["A", ""]
    assert update.stop_time_update[-1].arrival.time == at("7:06") + 30
    assert update.stop_time_update[-1].schedule_relationship != NO_DATA
    assert last_stop(ten_minutes_late) == "USUAL"


@pytest.mark.parametrize(("lon", "stop_id"), [(19.0, "USUAL"), (19.001, "OTHER")])
def test_the_last_stop_is_where_the_runs_own_tram_stands(lon: float, stop_id: str) -> None:
    own = tram("REGULAR", lon=lon, lat=47.52, vehicle_id="4938", stopped_at="OTHER")

    refresh = refreshed("7:07", own, tram("ARRIVING"))

    update = depot_update(refresh)
    last = update.stop_time_update[-1]
    assert last_stop(refresh) == stop_id
    assert last.HasField("stop_id") == (stop_id == "USUAL")
    assert last.arrival.time == at("7:07")
    # Every stop is recorded once, the last with the stop used.
    recorded = {(stop.trip_id, stop.stop_index): stop for stop in refresh.newly_passed}
    assert len(recorded) == len(refresh.newly_passed)
    assert recorded["DEPOT", 2] == PassedStop(DAY, "DEPOT", 2, at("7:07"), stop_id)


def test_the_stop_used_may_become_known_after_the_run_ended() -> None:
    off_the_tracks = tram("REGULAR", lon=19.0005, lat=47.52, vehicle_id="4938", stopped_at="OTHER")
    at_the_other = tram("REGULAR", lon=19.001, lat=47.52, vehicle_id="4938", stopped_at="OTHER")
    ended = {(DAY, "DEPOT"): {1: at("7:01"), 2: at("7:07")}}
    predictor = Predictor([PULL_OUT], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])

    def refresh(vehicle: OperatorVehicle) -> Refresh:
        feeds = OperatorFeeds({}, {"REGULAR": "4938"}, {"4938": vehicle})

        return predictor.trip_updates(feeds, at("7:09"), ended)

    assert refresh(off_the_tracks).newly_passed == []
    assert refresh(at_the_other).newly_passed == [PassedStop(DAY, "DEPOT", 2, at("7:07"), "OTHER")]


def test_a_finished_run_keeps_the_stop_it_used() -> None:
    predictor = Predictor([PULL_OUT], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])
    ended = {(DAY, "DEPOT"): {1: at("7:01"), 2: at("7:07")}}
    # Its tram has long left, and another one stands at the usual stop.
    feeds = OperatorFeeds({}, {}, {"583": tram("ARRIVING")})

    refresh = predictor.trip_updates(feeds, at("7:10"), ended, {(DAY, "DEPOT"): "OTHER"})

    update = depot_update(refresh)
    assert last_stop(refresh) == "OTHER"
    assert [stop.arrival.time for stop in update.stop_time_update] == [at("7:01"), at("7:07")]
    assert refresh.newly_passed == []


def after_the_departure(clock: str, shown: dict, passed: dict, *vehicles: OperatorVehicle, named: str = "") -> Refresh:
    """A refresh after the regular trip's departure at 7:16, for which BKK names the vehicle `named`, or none."""
    feeds = OperatorFeeds(
        last_stop_arrival={},
        vehicle_of_trip={"REGULAR": named} if named else {},
        vehicles={vehicle.vehicle_id: vehicle for vehicle in vehicles},
        departed={"REGULAR": at("7:16")},
    )
    predictor = Predictor([PULL_OUT], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])

    return predictor.trip_updates(feeds, at(clock), passed, shown_last_stops=shown)


ENDED_AT_THE_DEPARTURE = {(DAY, "DEPOT"): {2: at("7:16")}}


def test_a_run_whose_tram_is_never_named_keeps_the_stop_shown_last() -> None:
    """On 2 January 2027, BKK still hadn't named line 41's 4730, at F00568, when its 5:06 trip should have left."""
    staying = {"NEXT": at("7:30")}
    before = refreshed("7:15", tram("ARRIVING"), first_departure=staying)
    assert before.shown_last_stops == {(DAY, "DEPOT"): "OTHER"}

    at_the_departure = after_the_departure("7:16", before.shown_last_stops, {}, tram(""))

    assert last_stop(at_the_departure) == "OTHER"
    assert at_the_departure.newly_passed == [PassedStop(DAY, "DEPOT", 2, at("7:16"), shown_stop_id="OTHER")]
    # Nothing is shown anew for a run that is over: what was kept stands, hours later too.
    assert at_the_departure.shown_last_stops == {}
    for clock in ("7:17", "11:00"):
        assert last_stop(after_the_departure(clock, before.shown_last_stops, ENDED_AT_THE_DEPARTURE)) == "OTHER"


def test_the_stop_shown_follows_the_trams_until_the_run_ends() -> None:
    occupied, free = refreshed("7:02", tram("ARRIVING")), refreshed("7:03")

    shown = occupied.shown_last_stops | free.shown_last_stops

    assert shown == {(DAY, "DEPOT"): "USUAL"}
    assert last_stop(after_the_departure("7:16", shown, {})) == "USUAL"


def test_a_tram_named_after_the_departure_overrules_the_stop_shown() -> None:
    shown = {(DAY, "DEPOT"): "OTHER"}
    standing = tram("REGULAR", lat=47.52, vehicle_id="4730", stopped_at="OTHER")

    refresh = after_the_departure("7:18", shown, ENDED_AT_THE_DEPARTURE, standing, named="4730")

    assert last_stop(refresh) == "USUAL"
    assert refresh.newly_passed == [PassedStop(DAY, "DEPOT", 2, at("7:16"), "USUAL")]


@pytest.mark.parametrize(
    "vehicle",
    [
        pytest.param(tram("REGULAR", lat=47.52, vehicle_id="4730"), id="leaving, perhaps along the other stop's track"),
        pytest.param(tram("LATER", lat=47.52, vehicle_id="4730", stopped_at="OTHER"), id="back with a later trip"),
    ],
)
def test_after_the_departure_only_a_tram_still_waiting_counts(vehicle: OperatorVehicle) -> None:
    shown = {(DAY, "DEPOT"): "OTHER"}

    refresh = after_the_departure("7:18", shown, ENDED_AT_THE_DEPARTURE, vehicle, named="4730")

    assert last_stop(refresh) == "OTHER"
    assert refresh.newly_passed == []


def test_other_runs_to_the_stop_keep_it() -> None:
    # Only pull-outs end there to wait for a regular trip.
    chain = IndexChain("S", PULL_OUT.dates, "FG", "3410", None, PULL_OUT.trips)
    predictor = Predictor([chain], "Europe/Budapest", NEXT_TRIPS, [TERMINUS])

    refresh = predictor.trip_updates(OperatorFeeds({}, {}, {"583": tram("ARRIVING")}), at("7:02"))

    assert len(refresh.message.entity) == 0


def test_expected_first_departures_are_read_besides_past_ones() -> None:
    updates = gtfs_realtime_pb2.FeedMessage()
    updates.header.gtfs_realtime_version = "2.0"
    updates.header.timestamp = at("7:02")
    for trip_id, departure in (("LEFT", at("7:00")), ("WAITING", at("7:14"))):
        entity = updates.entity.add()
        entity.id = trip_id
        entity.trip_update.trip.trip_id = trip_id
        stop = entity.trip_update.stop_time_update.add()
        stop.stop_sequence = 1
        stop.departure.time = departure

    feeds = read_operator_feeds(updates.SerializeToString(), None)

    assert feeds.departed == {"LEFT": at("7:00")}
    assert feeds.first_departure == {"LEFT": at("7:00"), "WAITING": at("7:14")}


def test_a_trams_next_trip_is_its_blocks() -> None:
    def trip(trip_id: str, block_id: str, start: str, end: str, service_id: str = "TODAY") -> tuple[Trip, TripStops]:
        times = array("i", (seconds(start), seconds(end)))
        ends = ("FAR", "OTHER") if trip_id.startswith("TO") else ("OTHER", "FAR")

        return Trip(trip_id, "3170", service_id, block_id, "", "", ""), TripStops(
            ends, times, times, array("d", (0, 1))
        )

    # A block's sequence numbers are numbers, not text, and a line may have the same number on another service.
    trips = [
        trip("TO_9", "D1_3170_4_9", "6:20", "7:02"),
        trip("FROM_10", "D1_3170_4_10", "7:14", "7:56"),
        trip("TO_11", "D1_3170_4_11", "8:02", "8:40"),
        trip("TO_OTHER_TRAM", "D1_3170_5_9", "6:30", "7:10"),
        trip("FROM_OTHER_DAY", "D1_3170_4_10", "7:12", "7:50", service_id="SUNDAYS"),
        trip("TO_WITHOUT_BLOCK", "", "6:40", "7:20"),
    ]
    feed = TramFeed(
        stops={},
        routes={},
        trips={trip.trip_id: trip for trip, _ in trips},
        trip_stops={trip.trip_id: stops for trip, stops in trips},
        service_dates={},
    )

    assert next_trips(feed, {"TODAY"}, {"USUAL", "OTHER"}) == [NextTrip("TO_9", "FROM_10", seconds("7:14"))]


@pytest.mark.parametrize(
    ("lat", "lon", "stop_id"),
    [
        pytest.param(47.54811, 19.02979, "082201", id="line 17's 583, 12 December 7:02"),
        pytest.param(47.54852, 19.02895, "F00568", id="line 41's 4938 on the siding, 6:55"),
        pytest.param(47.54823, 19.02907, "F00568", id="line 19's 7369 on the stub, 6:55"),
        pytest.param(47.54849, 19.02993, None, id="line 1's 5834 at F00569, 7:02"),
    ],
)
def test_becsi_uts_tracks_tell_the_stops_of_recorded_trams(lat: float, lon: float, stop_id: str | None) -> None:
    assert BECSI_UT.stop_at(lat, lon) == stop_id
