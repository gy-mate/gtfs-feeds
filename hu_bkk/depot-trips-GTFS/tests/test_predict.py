import datetime
from zoneinfo import ZoneInfo

from depot_trips_gtfs.realtime.predict import (
    IndexChain,
    IndexLink,
    IndexStop,
    IndexTrip,
    OperatorFeeds,
    OperatorVehicle,
    Predictor,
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


def only_update(message):
    assert len(message.entity) == 1

    return message.entity[0].trip_update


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
    assert update.delay == now - (MIDNIGHT + scheduled_halfway)
    assert [stop.stop_id for stop in update.stop_time_update] == ["B"]


def test_vehicle_waiting_at_the_first_stop_is_not_early():
    at_a = OperatorVehicle("1234", "", "REGULAR", 47.5000, 19.0)
    now = MIDNIGHT + 20 * 3600 + 50 * 60

    update = only_update(Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(at_a, {}), now))

    assert update.delay == 0


def test_vehicle_far_from_the_chain_gives_no_prediction():
    elsewhere = OperatorVehicle("1234", "", "REGULAR", 47.40, 19.20)
    now = MIDNIGHT + 20 * 3600 + 60 * 60

    message = Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(elsewhere, {}), now)

    assert len(message.entity) == 0


def test_chains_outside_their_time_or_day_are_left_out():
    vehicle = OperatorVehicle("1234", "", "REGULAR", 47.5000, 19.0)
    next_day = MIDNIGHT + 30 * 3600 + 3 * 3600

    message = Predictor([PULL_IN], "Europe/Budapest").trip_updates(feeds(vehicle, {}), next_day)

    assert len(message.entity) == 0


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

    message = Predictor([chain], "Europe/Budapest").trip_updates(
        feeds(vehicle, {"REGULAR": arriving_ten_minutes_late}), now
    )

    delays = {entity.trip_update.trip.trip_id: entity.trip_update.delay for entity in message.entity}
    assert delays == {"DEPOT": 6 * 60, "SECOND": 2 * 60}
