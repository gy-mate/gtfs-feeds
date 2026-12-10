import datetime
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs.realtime.predict import (
    IndexChain,
    IndexLink,
    IndexStop,
    IndexTrip,
    OperatorFeeds,
    OperatorVehicle,
    Predictor,
    Refresh,
    read_operator_feeds,
)

BUDAPEST = ZoneInfo("Europe/Budapest")
SERVICE_DAY = datetime.date(2026, 10, 30)
MIDNIGHT = int(datetime.datetime.combine(SERVICE_DAY, datetime.time(), BUDAPEST).timestamp())

# A pull-in: the last regular trip ends at A at 20:51; the depot run leaves A at 20:55 for B and C (the depot gate).
STOP_A = IndexStop("A", 47.5000, 19.0000, 20 * 3600 + 55 * 60)
STOP_B = IndexStop("B", 47.5100, 19.0000, 21 * 3600 + 1 * 60)
STOP_C = IndexStop("C", 47.5200, 19.0000, 21 * 3600 + 6 * 60)
PULL_IN = IndexChain(
    service_id="S",
    dates=frozenset({SERVICE_DAY}),
    activity="FG",
    route_id="3010",
    link=IndexLink("REGULAR", "A", 20 * 3600 + 51 * 60),
    trips=(IndexTrip("DEPOT", 0, 1, (STOP_A, STOP_B, STOP_C)),),
)


def feeds(vehicle: OperatorVehicle, last_stop_arrival: dict[str, int]) -> OperatorFeeds:
    return OperatorFeeds(last_stop_arrival, {"REGULAR": vehicle.vehicle_id}, {vehicle.vehicle_id: vehicle})


def only_update(refresh: Refresh):
    assert len(refresh.message.entity) == 1

    return refresh.message.entity[0].trip_update


def test_pull_in_takes_the_last_regular_trips_delay_less_the_layover():
    vehicle = OperatorVehicle("1234", "Bécsi út", "REGULAR", 47.45, 19.0)
    now = MIDNIGHT + 20 * 3600 + 45 * 60
    arriving_ten_minutes_late = MIDNIGHT + 20 * 3600 + 61 * 60

    update = only_update(
        Predictor([PULL_IN], "Europe/Budapest").trip_updates(
            feeds(vehicle, {"REGULAR": arriving_ten_minutes_late}), now
        )
    )

    assert update.delay == 6 * 60
    assert [stop.stop_id for stop in update.stop_time_update] == ["A", "B"]
    assert update.stop_time_update[0].departure.time == MIDNIGHT + STOP_A.seconds + 6 * 60
    assert update.vehicle.id == "1234"


def test_pull_in_after_the_regular_trip_follows_the_vehicle_along_the_chain():
    halfway_to_b = OperatorVehicle("1234", "", "REGULAR", 47.5050, 19.0)
    now = MIDNIGHT + 20 * 3600 + 60 * 60

    update = only_update(Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(halfway_to_b, {}), now))

    scheduled_halfway = STOP_A.seconds + (STOP_B.seconds - STOP_A.seconds) // 2
    delay = now - (MIDNIGHT + scheduled_halfway)
    assert update.delay == delay
    # A, passed, with the time the delay puts it at, measured; B still to come.
    assert [stop.stop_id for stop in update.stop_time_update] == ["A", "B"]
    passed_a, coming_b = update.stop_time_update
    assert (passed_a.arrival.time, passed_a.arrival.HasField("uncertainty")) == (
        MIDNIGHT + STOP_A.seconds + delay,
        True,
    )
    assert (coming_b.arrival.time, coming_b.arrival.HasField("uncertainty")) == (
        MIDNIGHT + STOP_B.seconds + delay,
        False,
    )


def test_vehicle_waiting_at_the_first_stop_is_not_early():
    at_a = OperatorVehicle("1234", "", "REGULAR", 47.5000, 19.0)
    now = MIDNIGHT + 20 * 3600 + 50 * 60

    update = only_update(Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(at_a, {}), now))

    assert update.delay == 0


def test_vehicle_far_from_the_chain_gives_no_prediction():
    elsewhere = OperatorVehicle("1234", "", "REGULAR", 47.40, 19.20)
    now = MIDNIGHT + 20 * 3600 + 60 * 60

    refresh = Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(elsewhere, {}), now)

    assert len(refresh.message.entity) == 0


def test_chains_outside_their_time_or_day_are_left_out():
    vehicle = OperatorVehicle("1234", "", "REGULAR", 47.5000, 19.0)
    next_day = MIDNIGHT + 30 * 3600 + 3 * 3600

    refresh = Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(vehicle, {}), next_day)

    assert len(refresh.message.entity) == 0


def test_layover_between_trips_absorbs_the_delay():
    second = IndexTrip(
        "SECOND",
        0,
        1,
        (IndexStop("C", 47.52, 19.0, STOP_C.seconds + 4 * 60), IndexStop("D", 47.53, 19.0, STOP_C.seconds + 10 * 60)),
    )
    chain = IndexChain("S", frozenset({SERVICE_DAY}), "FG", "3010", PULL_IN.link, (*PULL_IN.trips, second))
    vehicle = OperatorVehicle("1234", "", "REGULAR", 47.45, 19.0)
    now = MIDNIGHT + 20 * 3600 + 45 * 60
    arriving_ten_minutes_late = MIDNIGHT + 20 * 3600 + 61 * 60

    refresh = Predictor([chain], "Europe/Budapest").trip_updates(
        feeds(vehicle, {"REGULAR": arriving_ten_minutes_late}), now
    )

    delays = {entity.trip_update.trip.trip_id: entity.trip_update.delay for entity in refresh.message.entity}
    assert delays == {"DEPOT": 6 * 60, "SECOND": 2 * 60}


def stop_times(update) -> list[tuple[str, int, bool]]:
    """Each listed stop's id, arrival time and whether it was measured (uncertainty given)."""
    return [(stop.stop_id, stop.arrival.time, stop.arrival.HasField("uncertainty")) for stop in update.stop_time_update]


def test_a_tram_at_the_runs_last_stop_finishes_it() -> None:
    at_b = OperatorVehicle("1234", "", "REGULAR", STOP_B.lat, STOP_B.lon)
    two_minutes_late = MIDNIGHT + STOP_B.seconds + 120

    refresh = Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(at_b, {}), two_minutes_late)

    # B, the run's last published stop, is passed: the run lists its stops as measured, none "arriving".
    update = only_update(refresh)
    assert stop_times(update) == [
        ("A", MIDNIGHT + STOP_A.seconds + 120, True),
        ("B", two_minutes_late, True),
    ]
    assert update.delay == 120
    assert {(stop.trip_id, stop.stop_index) for stop in refresh.newly_passed} == {("DEPOT", 0), ("DEPOT", 1)}


def test_a_finished_run_stays_four_hours_after_its_last_stop() -> None:
    passed_b = MIDNIGHT + STOP_B.seconds + 120
    passed = {(SERVICE_DAY, "DEPOT"): {0: MIDNIGHT + STOP_A.seconds + 120, 1: passed_b}}
    no_vehicles = OperatorFeeds({}, {}, {})
    predictor = Predictor([PULL_IN], "Europe/Budapest")

    still = only_update(predictor.trip_updates(no_vehicles, passed_b + 4 * 3600 - 60, passed))
    gone = predictor.trip_updates(no_vehicles, passed_b + 4 * 3600 + 60, passed)

    assert [stop[0] for stop in stop_times(still)] == ["A", "B"]
    assert (still.delay, still.HasField("vehicle")) == (120, False)
    assert len(gone.message.entity) == 0


def test_stops_passed_between_two_refreshes_are_timed_by_the_delay() -> None:
    stops = tuple(
        IndexStop(name, 47.50 + index / 100, 19.0, 21 * 3600 + index * 5 * 60) for index, name in enumerate("ABCD")
    )
    chain = IndexChain(
        "S",
        frozenset({SERVICE_DAY}),
        "GF",
        "3010",
        IndexLink("REGULAR", "D", 21 * 3600 + 20 * 60),
        (IndexTrip("RUN", 0, 3, stops),),
    )
    halfway_c_to_d = OperatorVehicle("1234", "", "REGULAR", 47.525, 19.0)
    now = MIDNIGHT + 21 * 3600 + 17 * 60 + 30  # scheduled halfway at 21:12:30: 5 min late
    known_a = MIDNIGHT + 21 * 3600 + 60

    refresh = Predictor([chain], "Europe/Budapest").trip_updates(
        feeds(halfway_c_to_d, {}), now, {(SERVICE_DAY, "RUN"): {0: known_a}}
    )

    # A keeps the time it was measured at; B and C, passed since, get their schedule plus the 5 minutes.
    assert stop_times(only_update(refresh)) == [
        ("A", known_a, True),
        ("B", MIDNIGHT + stops[1].seconds + 300, True),
        ("C", MIDNIGHT + stops[2].seconds + 300, True),
        ("D", MIDNIGHT + stops[3].seconds + 300, False),
    ]
    assert [stop.stop_index for stop in refresh.newly_passed] == [1, 2]


def trip_updates_naming(trip_id: str, vehicle_id: str) -> bytes:
    """BKK's TripUpdates with one trip and its vehicle."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    update = message.entity.add(id="1").trip_update
    update.trip.trip_id = trip_id
    update.vehicle.id = vehicle_id

    return message.SerializeToString()


def vehicle_positions(*vehicles: OperatorVehicle) -> bytes:
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    for vehicle in vehicles:
        position = message.entity.add(id=vehicle.vehicle_id).vehicle
        position.vehicle.id = vehicle.vehicle_id
        position.trip.trip_id = vehicle.trip_id
        position.position.latitude, position.position.longitude = vehicle.lat, vehicle.lon
        position.timestamp = vehicle.seen_at
        if vehicle.stopped_at:
            position.stop_id = vehicle.stopped_at
            position.current_status = gtfs_realtime_pb2.VehiclePosition.STOPPED_AT

    return message.SerializeToString()


def test_of_vehicle_positions_and_futar_the_fresher_report_wins() -> None:
    older = OperatorVehicle("1234", "", "REGULAR", 47.50, 19.0, seen_at=100)
    newer = OperatorVehicle("1234", "", "", 47.51, 19.0, seen_at=130)

    from_futar = read_operator_feeds(trip_updates_naming("OTHER", "9"), vehicle_positions(older), [newer])
    from_positions = read_operator_feeds(trip_updates_naming("OTHER", "9"), vehicle_positions(newer), [older])

    assert from_futar.vehicles["1234"].seen_at == from_positions.vehicles["1234"].seen_at == 130


def test_a_tram_only_futar_sees_is_followed_along_its_pull_in() -> None:
    # The regular trip is over, so VehiclePositions has dropped the tram; Futár still reports it, without a trip.
    halfway_to_b = OperatorVehicle("1234", "", "", 47.5050, 19.0, seen_at=MIDNIGHT + 21 * 3600)
    now = MIDNIGHT + 21 * 3600

    operator = read_operator_feeds(trip_updates_naming("REGULAR", "1234"), None, [halfway_to_b])
    update = only_update(Predictor([PULL_IN], "Europe/Budapest").trip_updates(operator, now))

    assert update.vehicle.id == "1234"
    assert [stop.stop_id for stop in update.stop_time_update] == ["A", "B"]


def test_the_feeds_name_where_a_vehicle_stands_and_which_trips_have_left() -> None:
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.timestamp = 1000
    for trip_id, departure in (("LEFT", 990), ("WAITING", 1010)):
        update = message.entity.add(id=trip_id).trip_update
        update.trip.trip_id = trip_id
        first = update.stop_time_update.add(stop_sequence=1, stop_id="X")
        first.departure.time = departure
    standing = OperatorVehicle("7", "", "LEFT", 47.5, 19.0, seen_at=995, stopped_at="X")

    operator = read_operator_feeds(message.SerializeToString(), vehicle_positions(standing))

    assert operator.departed == {"LEFT": 990}
    assert operator.vehicles["7"].stopped_at == "X"


# A pull-out from the depot (P) past Q to R, where its tram starts its regular trip NEXT from R (or from R2, another
# platform of the same name).
STOP_P = IndexStop("P", 47.5000, 19.0, 5 * 3600)
STOP_Q = IndexStop("Q", 47.5100, 19.0, 5 * 3600 + 5 * 60)
STOP_R = IndexStop("R", 47.5200, 19.0, 5 * 3600 + 10 * 60)


def pull_out(link_stop: str = "R") -> IndexChain:
    return IndexChain(
        "S",
        frozenset({SERVICE_DAY}),
        "GF",
        "3240",
        IndexLink("NEXT", link_stop, STOP_R.seconds + 2 * 60),
        (IndexTrip("OUT", 0, 2, (STOP_P, STOP_Q, STOP_R)),),
    )


PASSED_P_AND_Q = {(SERVICE_DAY, "OUT"): {0: MIDNIGHT + STOP_P.seconds, 1: MIDNIGHT + STOP_Q.seconds}}
JUST_BEFORE_R = (47.5190, 19.0)


def on_next(vehicle: OperatorVehicle, departed: dict[str, int] | None = None) -> OperatorFeeds:
    return OperatorFeeds({}, {"NEXT": vehicle.vehicle_id}, {vehicle.vehicle_id: vehicle}, departed or {})


def test_a_pull_out_ends_where_its_tram_stops() -> None:
    now = MIDNIGHT + STOP_R.seconds + 60
    standing = OperatorVehicle("7", "", "NEXT", *JUST_BEFORE_R, seen_at=now - 20, stopped_at="R")

    refresh = Predictor([pull_out()], "Europe/Budapest").trip_updates(on_next(standing), now, PASSED_P_AND_Q)

    assert [(stop.stop_index, stop.passed_at) for stop in refresh.newly_passed] == [(2, now - 20)]


def test_a_pull_out_ends_where_its_tram_stops_at_its_regular_trips_platform() -> None:
    now = MIDNIGHT + STOP_R.seconds + 60
    standing = OperatorVehicle("7", "", "NEXT", *JUST_BEFORE_R, seen_at=now - 20, stopped_at="R2")

    refresh = Predictor([pull_out("R2")], "Europe/Budapest").trip_updates(on_next(standing), now, PASSED_P_AND_Q)

    assert [(stop.stop_index, stop.passed_at) for stop in refresh.newly_passed] == [(2, now - 20)]


def test_a_pull_out_ends_for_good_when_its_regular_trip_leaves() -> None:
    departed = MIDNIGHT + STOP_R.seconds + 2 * 60
    elsewhere = OperatorVehicle("7", "", "NEXT", 47.60, 19.10)
    predictor = Predictor([pull_out()], "Europe/Budapest")

    ended = predictor.trip_updates(on_next(elsewhere, {"NEXT": departed}), departed + 30, PASSED_P_AND_Q)
    passed = {(SERVICE_DAY, "OUT"): {**PASSED_P_AND_Q[(SERVICE_DAY, "OUT")], 2: departed}}
    # Later, its tram on regular service crosses the pull-out's path: nothing more is recorded.
    back_on_the_path = OperatorVehicle("7", "", "OTHER", 47.5150, 19.0)
    later = predictor.trip_updates(on_next(back_on_the_path), departed + 40 * 60, passed)

    assert [(stop.stop_index, stop.passed_at) for stop in ended.newly_passed] == [(2, departed)]
    assert later.newly_passed == []
    assert [stop[0] for stop in stop_times(only_update(later))] == ["P", "Q", "R"]


def test_measured_times_stay_in_order_as_the_delay_shrinks() -> None:
    measured_p = MIDNIGHT + STOP_P.seconds + 4 * 60
    three_minutes_early_past_q = OperatorVehicle("7", "", "NEXT", 47.5150, 19.0)
    now = MIDNIGHT + STOP_Q.seconds + 150 - 3 * 60  # halfway from Q to R is scheduled 2.5 min after Q

    refresh = Predictor([pull_out()], "Europe/Budapest").trip_updates(
        on_next(three_minutes_early_past_q), now, {(SERVICE_DAY, "OUT"): {0: measured_p}}
    )

    # Q's schedule less the 3 minutes would put it before P's measured time: it gets P's.
    assert [(stop.stop_index, stop.passed_at) for stop in refresh.newly_passed] == [(1, measured_p)]
