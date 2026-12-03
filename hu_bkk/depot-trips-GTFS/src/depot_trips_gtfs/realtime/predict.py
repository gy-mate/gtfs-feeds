"""Predicts depot trips from the operator's TripUpdates and VehiclePositions.

Each vehicle chain (its depot runs on one service day, in order) gets one delay at a time, carried through its trips,
the internal runs without passengers included. Between two trips the layover absorbs what it can.

Pull-in: until the vehicle finishes its last regular trip, the delay comes from that trip's predicted arrival. After
it, the vehicle's position along the chain gives the delay.
Pull-out: the vehicle of the regular trip the chain leads into, wherever the operator's feeds name it, is placed along
the chain the same way. Without a vehicle, a chain gets no prediction and its trips keep their schedule.
"""

import datetime
import math
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2

# A vehicle further than this from every stretch of its chain isn't on it.
MAX_OFF_PATH_METRES = 300
# Chains are predicted from a while before they start until a while after their scheduled end.
LOOKAHEAD_SECONDS = 90 * 60
LOOKBACK_SECONDS = 60 * 60


@dataclass(frozen=True)
class IndexStop:
    stop_id: str
    lat: float
    lon: float
    seconds: int


@dataclass(frozen=True)
class IndexTrip:
    trip_id: str
    published_from: int | None
    published_to: int | None
    stops: tuple[IndexStop, ...]


@dataclass(frozen=True)
class IndexLink:
    trip_id: str
    stop_id: str
    scheduled_seconds: int


@dataclass(frozen=True)
class IndexChain:
    service_id: str
    dates: frozenset[datetime.date]
    activity: str
    route_id: str
    link: IndexLink | None
    trips: tuple[IndexTrip, ...]


@dataclass(frozen=True)
class OperatorVehicle:
    vehicle_id: str
    label: str
    trip_id: str
    lat: float
    lon: float


@dataclass(frozen=True)
class OperatorFeeds:
    """What the predictions read from the operator's realtime feeds."""

    last_stop_arrival: dict[str, int]
    vehicle_of_trip: dict[str, str]
    vehicles: dict[str, OperatorVehicle]


@dataclass(frozen=True)
class Prediction:
    delays: list[int]
    vehicle: OperatorVehicle
    next_stop_index: dict[str, int]


def parse_index(index: dict) -> list[IndexChain]:
    chains = []
    for chain in index["chains"]:
        link = chain["link"]
        chains.append(
            IndexChain(
                service_id=chain["service_id"],
                dates=frozenset(datetime.date.fromisoformat(date) for date in chain["dates"]),
                activity=chain["activity"],
                route_id=chain["route_id"],
                link=IndexLink(link["trip_id"], link["stop_id"], link["scheduled_seconds"]) if link else None,
                trips=tuple(
                    IndexTrip(
                        trip["trip_id"],
                        trip["published_from"],
                        trip["published_to"],
                        tuple(IndexStop(stop_id, lat, lon, seconds) for stop_id, lat, lon, seconds in trip["stops"]),
                    )
                    for trip in chain["trips"]
                ),
            )
        )

    return chains


def read_operator_feeds(trip_updates: bytes, vehicle_positions: bytes) -> OperatorFeeds:
    updates = gtfs_realtime_pb2.FeedMessage()
    updates.ParseFromString(trip_updates)
    positions = gtfs_realtime_pb2.FeedMessage()
    positions.ParseFromString(vehicle_positions)

    last_stop_arrival, vehicle_of_trip = {}, {}
    for entity in updates.entity:
        if not entity.HasField("trip_update"):
            continue

        update = entity.trip_update
        trip_id = update.trip.trip_id
        if update.vehicle.id:
            vehicle_of_trip[trip_id] = update.vehicle.id
        if update.stop_time_update and update.stop_time_update[-1].arrival.time:
            last_stop_arrival[trip_id] = update.stop_time_update[-1].arrival.time

    vehicles = {}
    for entity in positions.entity:
        if not entity.HasField("vehicle"):
            continue

        position = entity.vehicle
        vehicle = OperatorVehicle(
            vehicle_id=position.vehicle.id,
            label=position.vehicle.label,
            trip_id=position.trip.trip_id,
            lat=position.position.latitude,
            lon=position.position.longitude,
        )
        vehicles[vehicle.vehicle_id] = vehicle
        if vehicle.trip_id:
            vehicle_of_trip.setdefault(vehicle.trip_id, vehicle.vehicle_id)

    return OperatorFeeds(last_stop_arrival, vehicle_of_trip, vehicles)


class Predictor:
    def __init__(self, chains: list[IndexChain], timezone: str) -> None:
        self.chains = chains
        self.timezone = ZoneInfo(timezone)

    def trip_updates(self, operator: OperatorFeeds, now: int) -> gtfs_realtime_pb2.FeedMessage:
        message = gtfs_realtime_pb2.FeedMessage()
        message.header.gtfs_realtime_version = "2.0"
        message.header.incrementality = gtfs_realtime_pb2.FeedHeader.FULL_DATASET
        message.header.timestamp = now

        for chain, service_day in self._active(now):
            midnight = int(service_day.timestamp())
            prediction = _predict(chain, midnight, operator, now)
            if prediction is None:
                continue

            for trip, delay in zip(chain.trips, prediction.delays, strict=True):
                if trip.published_from is not None and trip.published_to is not None:
                    _add_trip_update(message, chain, trip, delay, prediction, midnight, service_day)

        return message

    def _active(self, now: int) -> list[tuple[IndexChain, datetime.datetime]]:
        """The chains running around `now`, with the midnight of their service day; yesterday's run past midnight."""
        today = datetime.datetime.fromtimestamp(now, self.timezone).date()
        active = []
        for chain in self.chains:
            for date in (today - datetime.timedelta(days=1), today):
                if date not in chain.dates:
                    continue

                midnight = datetime.datetime.combine(date, datetime.time(), self.timezone)
                start = int(midnight.timestamp()) + chain.trips[0].stops[0].seconds
                end = int(midnight.timestamp()) + chain.trips[-1].stops[-1].seconds
                if start - LOOKAHEAD_SECONDS <= now <= end + LOOKBACK_SECONDS:
                    active.append((chain, midnight))

        return active


def _predict(chain: IndexChain, midnight: int, operator: OperatorFeeds, now: int) -> Prediction | None:
    if chain.link is None:
        return None

    vehicle_id = operator.vehicle_of_trip.get(chain.link.trip_id)
    vehicle = operator.vehicles.get(vehicle_id) if vehicle_id else None
    if vehicle is None:
        return None

    predicted_arrival = operator.last_stop_arrival.get(chain.link.trip_id)
    still_on_regular_trip = chain.activity == "FG" and predicted_arrival is not None and predicted_arrival > now
    if still_on_regular_trip:
        arrival_delay = predicted_arrival - (midnight + chain.link.scheduled_seconds)
        layover = chain.trips[0].stops[0].seconds - chain.link.scheduled_seconds

        return Prediction(_carried(chain, 0, max(0, arrival_delay - layover)), vehicle, {})

    placement = _place(vehicle, chain, midnight, now)
    if placement is None:
        return None

    trip_index, next_stop, delay = placement
    next_stop_index = {chain.trips[index].trip_id: len(chain.trips[index].stops) for index in range(trip_index)}
    next_stop_index[chain.trips[trip_index].trip_id] = next_stop

    return Prediction(_carried(chain, trip_index, delay), vehicle, next_stop_index)


def _place(vehicle: OperatorVehicle, chain: IndexChain, midnight: int, now: int) -> tuple[int, int, int] | None:
    """Where along the chain the vehicle is, as (trip, next stop, delay), from the nearest stretch between two stops."""
    best = None
    for trip_index, trip in enumerate(chain.trips):
        for stop_index in range(len(trip.stops) - 1):
            fraction, metres = _projection(vehicle.lat, vehicle.lon, trip.stops[stop_index], trip.stops[stop_index + 1])
            if best is None or metres < best[0]:
                best = (metres, trip_index, stop_index, fraction)

    if best is None or best[0] > MAX_OFF_PATH_METRES:
        return None

    _, trip_index, stop_index, fraction = best
    start, end = chain.trips[trip_index].stops[stop_index], chain.trips[trip_index].stops[stop_index + 1]
    scheduled_here = midnight + start.seconds + round((end.seconds - start.seconds) * fraction)
    delay = now - scheduled_here
    at_first_stop = trip_index == 0 and stop_index == 0 and fraction == 0

    # A vehicle still waiting at the chain's first stop before its departure is on time, not early.
    return trip_index, stop_index + (1 if fraction > 0 else 0), max(0, delay) if at_first_stop else delay


def _carried(chain: IndexChain, from_trip: int, delay: int) -> list[int]:
    """The delay of each trip, carried from `from_trip` on: each layover absorbs what it can."""
    delays = [0] * len(chain.trips)
    current = delay
    for index in range(from_trip, len(chain.trips)):
        if index > from_trip:
            layover = chain.trips[index].stops[0].seconds - chain.trips[index - 1].stops[-1].seconds
            current = max(0, current - layover)
        delays[index] = current

    return delays


def _add_trip_update(
    message: gtfs_realtime_pb2.FeedMessage,
    chain: IndexChain,
    trip: IndexTrip,
    delay: int,
    prediction: Prediction,
    midnight: int,
    service_day: datetime.datetime,
) -> None:
    published_from, published_to = trip.published_from, trip.published_to
    if published_from is None or published_to is None:
        return

    first_stop = max(published_from, prediction.next_stop_index.get(trip.trip_id, 0))
    if first_stop > published_to:
        return

    entity = message.entity.add()
    entity.id = f"{trip.trip_id}-{service_day:%Y%m%d}"
    update = entity.trip_update
    update.trip.trip_id = trip.trip_id
    update.trip.route_id = chain.route_id
    update.trip.start_date = f"{service_day:%Y%m%d}"
    update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.SCHEDULED
    update.vehicle.id = prediction.vehicle.vehicle_id
    if prediction.vehicle.label:
        update.vehicle.label = prediction.vehicle.label

    update.delay = delay
    for index in range(first_stop, published_to + 1):
        stop = trip.stops[index]
        stop_time_update = update.stop_time_update.add()
        stop_time_update.stop_sequence = index - published_from + 1
        stop_time_update.stop_id = stop.stop_id
        stop_time_update.arrival.time = midnight + stop.seconds + delay
        stop_time_update.departure.time = midnight + stop.seconds + delay


def _projection(lat: float, lon: float, start: IndexStop, end: IndexStop) -> tuple[float, float]:
    """How far along the stretch from `start` to `end` the point lies (0–1), and how far from it, in metres."""
    scale = math.cos(math.radians(lat))
    ax, ay = start.lon * scale, start.lat
    bx, by = end.lon * scale, end.lat
    px, py = lon * scale, lat
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_squared))
    nearest_lat, nearest_lon = ay + dy * fraction, (ax + dx * fraction) / scale

    return fraction, _metres(lat, lon, nearest_lat, nearest_lon)


def _metres(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    mean_latitude = math.radians((lat_a + lat_b) / 2)
    north = math.radians(lat_b - lat_a) * 6_371_000
    east = math.radians(lon_b - lon_a) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)
