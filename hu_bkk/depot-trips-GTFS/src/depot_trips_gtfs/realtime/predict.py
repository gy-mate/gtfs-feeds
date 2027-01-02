"""Predicts depot trips from the operator's TripUpdates and VehiclePositions.

Each vehicle chain (its depot runs on one service day, in order) gets one delay at a time, carried through its trips,
the internal runs without passengers included. Between two trips the layover absorbs what it can.

Pull-in: until the vehicle finishes its last regular trip, the delay comes from that trip's predicted arrival. After
it, the vehicle's position along the chain gives the delay.
Pull-out: the vehicle of the regular trip the chain leads into, wherever the operator's feeds name it, is placed along
the chain the same way. Without a vehicle, a chain gets no prediction and its trips keep their schedule.

A stop counts as passed once the vehicle reaches it; it is timed then, by the delay measured then, never before the
stops before it, and keeps that time. Updates list a trip's passed stops with those times, and a trip whose last
published stop is passed stays in the feed for FINISHED_RUN_SECONDS, with its passed stops only.

A chain ends at its last stop: when its vehicle is reported standing there (for a pull-out, also at its regular trip's
first stop), when it reaches it, or, for a pull-out, when its regular trip leaves. Once over, it is placed no more.

At some termini (LastStopChoice), a pull-out's last stop depends on the other trams. While one stands on the usual
stop's track, and its next departure comes after the pull-out's arrival, or the pull-out is due already, the
pull-out's update assigns the other stop.
The next trip is known from the operator's Schedule feed as soon as a tram arrives (NextTrip), its departure from the
TripUpdates, or the timetable where they lack it. Trams still on their way there aren't counted, as nothing tells which
track they take, nor those that had no trip yet, as they may be the pull-out's own. Once the pull-out's own vehicle is
named and stands at the terminus, its last stop is the one it stands at, for good. Where the operator names it only after
its regular trip's departure, or never, the pull-out keeps the stop shown last until then.
"""

import datetime
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs.realtime.geometry import LastStopChoice, projection

# A vehicle further than this from every stretch of its chain isn't on it.
MAX_OFF_PATH_METRES = 300
# Chains are predicted from a while before they start until a while after their scheduled end.
LOOKAHEAD_SECONDS = 90 * 60
LOOKBACK_SECONDS = 60 * 60
# A finished run stays in the feed this long after its last stop, with when its tram passed each stop.
FINISHED_RUN_SECONDS = 4 * 3600
# A run may start this much before its schedule; until then, the vehicle's reports can't end it.
EARLY_START_SECONDS = 30 * 60

# When a run's tram passed each of its stops, by (service date, trip_id): stop index → Unix time.
type PassedTimes = Mapping[tuple[datetime.date, str], Mapping[int, int]]
# Where runs whose last stop is chosen live end, by (service date, trip_id): a stop_id.
type LastStops = Mapping[tuple[datetime.date, str], str]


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
    # The line the trip is published under, where it differs from its chain's.
    route_id: str | None = None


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
class NextTrip:
    """What a tram goes on with after one of the operator's trips: the next trip of its block."""

    trip_id: str
    next_trip_id: str
    # The next trip's scheduled departure, in seconds past the service day's midnight.
    departure_seconds: int


# The next trips of each service day.
type NextTrips = Mapping[datetime.date, Sequence[NextTrip]]


@dataclass(frozen=True)
class _Departure:
    """When a tram is scheduled to leave the terminus, and with which trip, unless it leaves on a pull-in."""

    scheduled: int
    trip_id: str | None = None


@dataclass(frozen=True)
class OperatorVehicle:
    vehicle_id: str
    label: str
    trip_id: str
    lat: float
    lon: float
    # When the position was reported (Unix time; 0 where the source doesn't say).
    seen_at: int = 0
    # The stop the vehicle is reported standing at (STOPPED_AT); empty while it is between stops.
    stopped_at: str = ""


@dataclass(frozen=True)
class OperatorFeeds:
    """What the predictions read from the operator's realtime feeds."""

    last_stop_arrival: dict[str, int]
    vehicle_of_trip: dict[str, str]
    vehicles: dict[str, OperatorVehicle]
    # When trips left their first stop, for those that have.
    departed: dict[str, int] = field(default_factory=dict)
    # When trips left or are expected to leave their first stop.
    first_departure: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Prediction:
    delays: list[int]
    vehicle: OperatorVehicle
    next_stop_index: dict[str, int]
    # The delay where the vehicle was placed along the chain; None while it is still on its regular trip.
    placed_delay: int | None = None


@dataclass(frozen=True)
class PassedStop:
    """A stop a trip's vehicle passed, and when."""

    service_date: datetime.date
    trip_id: str
    stop_index: int
    passed_at: int
    # For a last stop chosen live, the stop the vehicle really stood at, once known.
    used_stop_id: str | None = None
    # For one whose vehicle wasn't seen there by the run's end, the stop the updates showed last.
    shown_stop_id: str | None = None


@dataclass(frozen=True)
class Refresh:
    """One refresh's TripUpdates, and the stops passed since the ones already known."""

    message: gtfs_realtime_pb2.FeedMessage
    newly_passed: list[PassedStop] = field(default_factory=list)
    # The last stops shown now for the runs not yet over whose last stop is chosen live.
    shown_last_stops: dict[tuple[datetime.date, str], str] = field(default_factory=dict)


def read_operator_feeds(
    trip_updates: bytes, vehicle_positions: bytes | None, futar_vehicles: Sequence[OperatorVehicle] = ()
) -> OperatorFeeds:
    """The operator's predictions and vehicles: positions from GTFS-RT's VehiclePositions and Futár's, the freshest
    report of each vehicle kept, as either may lack vehicles (Futár has the trams without a trip) or be down."""
    updates = gtfs_realtime_pb2.FeedMessage()
    updates.ParseFromString(trip_updates)
    positions = gtfs_realtime_pb2.FeedMessage()
    if vehicle_positions is not None:
        positions.ParseFromString(vehicle_positions)

    last_stop_arrival, vehicle_of_trip, departed, first_departure = {}, {}, {}, {}
    for entity in updates.entity:
        if not entity.HasField("trip_update"):
            continue

        update = entity.trip_update
        trip_id = update.trip.trip_id
        if update.vehicle.id:
            vehicle_of_trip[trip_id] = update.vehicle.id
        if update.stop_time_update and update.stop_time_update[-1].arrival.time:
            last_stop_arrival[trip_id] = update.stop_time_update[-1].arrival.time
        first_stop = update.stop_time_update[0] if update.stop_time_update else None
        if first_stop is not None and first_stop.stop_sequence == 1:
            departure = first_stop.departure.time
            if departure:
                first_departure[trip_id] = departure
            if departure and departure <= updates.header.timestamp:
                departed[trip_id] = departure

    stopped_at = gtfs_realtime_pb2.VehiclePosition.STOPPED_AT
    reported = [
        OperatorVehicle(
            vehicle_id=entity.vehicle.vehicle.id,
            label=entity.vehicle.vehicle.label,
            trip_id=entity.vehicle.trip.trip_id,
            lat=entity.vehicle.position.latitude,
            lon=entity.vehicle.position.longitude,
            seen_at=entity.vehicle.timestamp,
            stopped_at=entity.vehicle.stop_id if entity.vehicle.current_status == stopped_at else "",
        )
        for entity in positions.entity
        if entity.HasField("vehicle")
    ]
    vehicles: dict[str, OperatorVehicle] = {}
    for vehicle in [*reported, *futar_vehicles]:
        known = vehicles.get(vehicle.vehicle_id)
        if known is None or vehicle.seen_at > known.seen_at:
            vehicles[vehicle.vehicle_id] = vehicle

    for vehicle in vehicles.values():
        if vehicle.trip_id:
            vehicle_of_trip.setdefault(vehicle.trip_id, vehicle.vehicle_id)

    return OperatorFeeds(last_stop_arrival, vehicle_of_trip, vehicles, departed, first_departure)


class Predictor:
    def __init__(
        self,
        chains: list[IndexChain],
        timezone: str,
        next_trips: NextTrips | None = None,
        last_stop_choices: Sequence[LastStopChoice] = (),
    ) -> None:
        self.chains = chains
        self.timezone = ZoneInfo(timezone)
        self.last_stop_choices = {choice.usual.stop_id: choice for choice in last_stop_choices}
        self.departures = self._departures(next_trips or {})

    def trip_updates(
        self,
        operator: OperatorFeeds,
        now: int,
        passed: PassedTimes | None = None,
        used_last_stops: LastStops | None = None,
        shown_last_stops: LastStops | None = None,
    ) -> Refresh:
        """The TripUpdates at `now`: the predicted chains' trips, with the stops they passed, and the trips finished
        within FINISHED_RUN_SECONDS. `passed` holds the stops already known to be passed, `used_last_stops` the last
        stops known to be really used, and `shown_last_stops` those the earlier refreshes showed last."""
        passed = passed or {}
        used_last_stops = used_last_stops or {}
        shown_last_stops = shown_last_stops or {}
        shown_now = {}
        occupied_until = {
            stop_id: self._occupied_until(choice, operator, now) for stop_id, choice in self.last_stop_choices.items()
        }
        message = gtfs_realtime_pb2.FeedMessage()
        message.header.gtfs_realtime_version = "2.0"
        message.header.incrementality = gtfs_realtime_pb2.FeedHeader.FULL_DATASET
        message.header.timestamp = now
        newly_passed = []

        for chain, service_day, predicted in self._around(now):
            midnight = int(service_day.timestamp())
            date = service_day.date()
            # The chain's passed stops, by trip: those known, then those passed now.
            known = {trip.trip_id: dict(passed.get((date, trip.trip_id), {})) for trip in chain.trips}
            passed_now: list[PassedStop] = []
            prediction = None
            # A chain that is over is placed no more: a vehicle seen later on its path records nothing.
            if predicted and not _over(chain, known):
                prediction = _predict(chain, midnight, operator, now)
                passed_now = _newly_passed(chain, date, midnight, prediction, known, now) if prediction else []
                for stop in passed_now:
                    known[stop.trip_id][stop.stop_index] = stop.passed_at
                end = _ended(chain, date, midnight, operator, prediction, known, now)
                if end is not None:
                    known[end.trip_id][end.stop_index] = end.passed_at
                    passed_now.append(end)

            final = chain.trips[-1]
            run = (date, final.trip_id)
            end_place = (final.trip_id, _end_index(final))
            last_stop_id = used_last_stops.get(run)
            choice = self._last_stop_choice(chain)
            if choice is not None and last_stop_id is None:
                used = _used_last_stop(chain, choice, date, midnight, operator, known, now) if predicted else None
                if used is not None:
                    last_stop_id = used.used_stop_id
                    known[used.trip_id][used.stop_index] = used.passed_at
                    # It may have been passed now too, without the stop used.
                    passed_now = [stop for stop in passed_now if (stop.trip_id, stop.stop_index) != end_place] + [used]
                elif _over(chain, known):
                    last_stop_id = shown_last_stops.get(run)
                    passed_now = [
                        replace(stop, shown_stop_id=last_stop_id)
                        if (stop.trip_id, stop.stop_index) == end_place
                        else stop
                        for stop in passed_now
                    ]
                elif predicted:
                    arrival = midnight + final.stops[-1].seconds + (prediction.delays[-1] if prediction else 0)
                    occupied = _occupied_at(arrival, chain, operator, occupied_until[choice.usual.stop_id], now)
                    last_stop_id = choice.other.stop_id if occupied else choice.usual.stop_id
                    shown_now[run] = last_stop_id

            newly_passed += passed_now
            for index, trip in enumerate(chain.trips):
                delay = prediction.delays[index] if prediction is not None else None
                _add_trip_update(
                    message,
                    chain,
                    trip,
                    delay,
                    prediction,
                    known[trip.trip_id],
                    last_stop_id if trip is final else None,
                    midnight,
                    service_day,
                    now,
                )

        return Refresh(message, newly_passed, shown_now)

    def _last_stop_choice(self, chain: IndexChain) -> LastStopChoice | None:
        """The two stops the chain may end at, for a pull-out whose last stop is chosen live."""
        final = chain.trips[-1]
        if chain.activity != "GF" or final.published_to != len(final.stops) - 1:
            return None

        return self.last_stop_choices.get(final.stops[-1].stop_id)

    def _departures(self, next_trips: NextTrips) -> dict[str, dict[datetime.date, _Departure]]:
        """When the trams named for a trip at the termini of `last_stop_choices` are scheduled to leave it, by that
        trip and service day. The trip is one starting there, or the one they arrived with: they go on with the next
        trip of their block or on a pull-in, whichever is first."""
        departures: dict[str, dict[datetime.date, _Departure]] = defaultdict(dict)

        def add(trip_id: str, date: datetime.date, seconds: int, leaves_with: str | None) -> None:
            midnight = datetime.datetime.combine(date, datetime.time(), self.timezone)
            departure = _Departure(int(midnight.timestamp()) + seconds, leaves_with)
            known = departures[trip_id].get(date)
            if known is None or departure.scheduled < known.scheduled:
                departures[trip_id][date] = departure

        for date, trips in next_trips.items():
            for trip in trips:
                add(trip.trip_id, date, trip.departure_seconds, trip.next_trip_id)
                add(trip.next_trip_id, date, trip.departure_seconds, trip.next_trip_id)

        terminus_stops = {
            platform.stop_id for choice in self.last_stop_choices.values() for platform in (choice.usual, choice.other)
        }
        for chain in self.chains:
            link = chain.link
            if link is None or link.stop_id not in terminus_stops:
                continue

            for date in chain.dates:
                if chain.activity == "GF":
                    add(link.trip_id, date, link.scheduled_seconds, link.trip_id)
                else:
                    add(link.trip_id, date, chain.trips[0].stops[0].seconds, None)

        return dict(departures)

    def _occupied_until(self, choice: LastStopChoice, operator: OperatorFeeds, now: int) -> dict[str, int]:
        """When each vehicle standing at the usual stop leaves, or should have left, by vehicle ID. Those whose next
        departure isn't known aren't listed."""
        trips_of_vehicle = defaultdict(list)
        for trip_id, vehicle_id in operator.vehicle_of_trip.items():
            trips_of_vehicle[vehicle_id].append(trip_id)

        occupied_until = {}
        for vehicle in operator.vehicles.values():
            if choice.stop_at(vehicle.lat, vehicle.lon) != choice.usual.stop_id:
                continue

            # Between two trips a vehicle may have none for a minute; the TripUpdates still name it on those it ran. One
            # that has had no other for longer may be a pull-out's own.
            trip_ids = [vehicle.trip_id] if vehicle.trip_id else trips_of_vehicle[vehicle.vehicle_id]
            leaves_at = max((self._leaves_at(trip_id, operator, now) for trip_id in trip_ids), default=0)
            if leaves_at > now or (vehicle.trip_id and leaves_at):
                occupied_until[vehicle.vehicle_id] = leaves_at

        return occupied_until

    def _leaves_at(self, trip_id: str, operator: OperatorFeeds, now: int) -> int:
        """When a tram named for the trip leaves the terminus; 0 where that isn't known."""
        departures = self.departures.get(trip_id)
        if not departures:
            return 0

        departure = min(departures.values(), key=lambda departure: abs(departure.scheduled - now))
        if departure.trip_id is None:
            return departure.scheduled

        return operator.first_departure.get(departure.trip_id, departure.scheduled)

    def _around(self, now: int) -> list[tuple[IndexChain, datetime.datetime, bool]]:
        """Yesterday's and today's chains that may have updates at `now`, with the midnight of their service day, and
        whether they are predicted: from LOOKAHEAD_SECONDS before they start until LOOKBACK_SECONDS after their
        scheduled end. Their trips that finished within FINISHED_RUN_SECONDS are listed too."""
        today = datetime.datetime.fromtimestamp(now, self.timezone).date()
        around = []
        for chain in self.chains:
            for date in (today - datetime.timedelta(days=1), today):
                if date not in chain.dates:
                    continue

                midnight = datetime.datetime.combine(date, datetime.time(), self.timezone)
                start = int(midnight.timestamp()) + chain.trips[0].stops[0].seconds
                end = int(midnight.timestamp()) + chain.trips[-1].stops[-1].seconds
                if now < start - LOOKAHEAD_SECONDS:
                    continue

                predicted = now <= end + LOOKBACK_SECONDS
                if predicted or now <= end + LOOKBACK_SECONDS + FINISHED_RUN_SECONDS:
                    around.append((chain, midnight, predicted))

        return around


def _own_vehicle(chain: IndexChain, operator: OperatorFeeds) -> OperatorVehicle | None:
    """The vehicle the operator names for the regular trip the chain meets, where its position is known."""
    if chain.link is None:
        return None

    return operator.vehicles.get(operator.vehicle_of_trip.get(chain.link.trip_id, ""))


def _used_last_stop(
    chain: IndexChain,
    choice: LastStopChoice,
    service_date: datetime.date,
    midnight: int,
    operator: OperatorFeeds,
    known: Mapping[str, Mapping[int, int]],
    now: int,
) -> PassedStop | None:
    """A pull-out's last stop, passed, with the stop its own vehicle is at, from when the run may start. Being there
    ends the run, even where the vehicle rolls on at once. After its regular trip's departure, which passes without a
    vehicle too, it counts only while it stands there: once it leaves, its way goes along the other stop's track."""
    vehicle = _own_vehicle(chain, operator)
    if vehicle is None or chain.link is None:
        return None
    if now < midnight + chain.trips[0].stops[0].seconds - EARLY_START_SECONDS:
        return None

    waiting = bool(vehicle.stopped_at) and vehicle.trip_id in ("", chain.link.trip_id)
    if chain.link.trip_id in operator.departed and not waiting:
        return None

    stop_id = choice.stop_at(vehicle.lat, vehicle.lon)
    if stop_id is None:
        return None

    final = chain.trips[-1]
    end = _end_index(final)
    passed_at = known[final.trip_id].get(end)
    if passed_at is None:
        passed_at = _end_time(vehicle.seen_at or now, known, now)

    return PassedStop(service_date, final.trip_id, end, passed_at, stop_id)


def _occupied_at(
    arrival: int, chain: IndexChain, operator: OperatorFeeds, occupied_until: Mapping[str, int], now: int
) -> bool:
    """Whether another vehicle still stands at the stop when the chain's own arrives. Where that is due already, any
    vehicle there does, even one that should have left."""
    own = _own_vehicle(chain, operator)

    return any(
        arrival <= now or leaves_at > arrival
        for vehicle_id, leaves_at in occupied_until.items()
        if own is None or vehicle_id != own.vehicle_id
    )


def _predict(chain: IndexChain, midnight: int, operator: OperatorFeeds, now: int) -> Prediction | None:
    vehicle = _own_vehicle(chain, operator)
    if vehicle is None or chain.link is None:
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

    return Prediction(_carried(chain, trip_index, delay), vehicle, next_stop_index, delay)


def _place(vehicle: OperatorVehicle, chain: IndexChain, midnight: int, now: int) -> tuple[int, int, int] | None:
    """Where along the chain the vehicle is, as (trip, next stop, delay), from the nearest stretch between two stops."""
    best = None
    for trip_index, trip in enumerate(chain.trips):
        for stop_index in range(len(trip.stops) - 1):
            start, end = trip.stops[stop_index], trip.stops[stop_index + 1]
            fraction, metres = projection(vehicle.lat, vehicle.lon, (start.lat, start.lon), (end.lat, end.lon))
            if best is None or metres < best[0]:
                best = (metres, trip_index, stop_index, fraction)

    if best is None or best[0] > MAX_OFF_PATH_METRES:
        return None

    _, trip_index, stop_index, fraction = best
    start, end = chain.trips[trip_index].stops[stop_index], chain.trips[trip_index].stops[stop_index + 1]
    scheduled_here = midnight + start.seconds + round((end.seconds - start.seconds) * fraction)
    delay = now - scheduled_here
    at_first_stop = trip_index == 0 and stop_index == 0 and fraction == 0
    # A vehicle at the stretch's end stop, or past it where the chain ends, has reached that stop: it is passed. (A
    # vehicle standing at a stop between two stretches is placed at the end of the first, as it is nearer first.)
    if fraction >= 1:
        next_stop = stop_index + 2
    elif fraction > 0:
        next_stop = stop_index + 1
    else:
        next_stop = stop_index

    # A vehicle still waiting at the chain's first stop before its departure is on time, not early.
    return trip_index, next_stop, max(0, delay) if at_first_stop else delay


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


def _newly_passed(
    chain: IndexChain,
    service_date: datetime.date,
    midnight: int,
    prediction: Prediction,
    known: Mapping[str, Mapping[int, int]],
    now: int,
) -> list[PassedStop]:
    """The stops the vehicle has passed that weren't known to be: each timed by the delay measured now, so a stop
    passed between two refreshes gets the time the vehicle's lateness puts it at, never one after now nor before the
    stops before it. `known` holds the chain's passed stops by trip."""
    if prediction.placed_delay is None:
        return []

    newly = []
    floor = 0
    for trip in chain.trips:
        times = known[trip.trip_id]
        for stop_index in range(prediction.next_stop_index.get(trip.trip_id, 0)):
            if stop_index in times:
                floor = max(floor, times[stop_index])
                continue

            measured = midnight + trip.stops[stop_index].seconds + prediction.placed_delay
            passed_at = min(now, max(measured, floor))
            newly.append(PassedStop(service_date, trip.trip_id, stop_index, passed_at))
            floor = passed_at

    return newly


def _end_index(trip: IndexTrip) -> int:
    """The stop a trip ends at for passengers; for an internal trip, its last."""
    return trip.published_to if trip.published_to is not None else len(trip.stops) - 1


def _over(chain: IndexChain, known: Mapping[str, Mapping[int, int]]) -> bool:
    final = chain.trips[-1]

    return _end_index(final) in known[final.trip_id]


def _ended(
    chain: IndexChain,
    service_date: datetime.date,
    midnight: int,
    operator: OperatorFeeds,
    prediction: Prediction | None,
    known: Mapping[str, Mapping[int, int]],
    now: int,
) -> PassedStop | None:
    """The chain's last stop, passed, where the vehicle's own reports end the run though it wasn't placed there:
    1. the vehicle stands at the last stop, or for a pull-out at its regular trip's first stop (the same stop or a
       platform of the same name), timed at that report;
    2. (reaching the last stop is `_newly_passed`'s;)
    3. a pull-out's regular trip has left its first stop, timed at that departure.
    A run can't end before it may start (EARLY_START_SECONDS before its schedule)."""
    final = chain.trips[-1]
    end = _end_index(final)
    if end in known[final.trip_id] or now < midnight + chain.trips[0].stops[0].seconds - EARLY_START_SECONDS:
        return None

    link = chain.link
    vehicle = prediction.vehicle if prediction is not None else _own_vehicle(chain, operator)

    pull_out = chain.activity == "GF" and link is not None
    end_stops = {final.stops[end].stop_id} | ({link.stop_id} if pull_out and link is not None else set())
    if vehicle is not None and vehicle.stopped_at in end_stops:
        ended_at = vehicle.seen_at or now
    elif pull_out and link is not None and link.trip_id in operator.departed:
        ended_at = operator.departed[link.trip_id]
    else:
        return None

    return PassedStop(service_date, final.trip_id, end, _end_time(ended_at, known, now))


def _end_time(ended_at: int, known: Mapping[str, Mapping[int, int]], now: int) -> int:
    """When a chain ended: not before the stops it passed, nor after now."""
    floor = max((time for times in known.values() for time in times.values()), default=0)

    return min(now, max(ended_at, floor))


def _add_trip_update(
    message: gtfs_realtime_pb2.FeedMessage,
    chain: IndexChain,
    trip: IndexTrip,
    delay: int | None,
    prediction: Prediction | None,
    passed: Mapping[int, int],
    last_stop_id: str | None,
    midnight: int,
    service_day: datetime.datetime,
    now: int,
) -> None:
    """The trip's update: its published stops passed, with when, then those still to come, predicted. A finished trip
    keeps its passed stops for FINISHED_RUN_SECONDS; an unfinished one without a prediction gets no update, except for
    its last stop, without times, where that changed. last_stop_id: where the trip ends, if that is chosen live."""
    published_from, published_to = trip.published_from, trip.published_to
    if published_from is None or published_to is None:
        return

    last_stop_changed = last_stop_id not in (None, trip.stops[published_to].stop_id)
    finished = published_to in passed
    if finished:
        if now > passed[published_to] + FINISHED_RUN_SECONDS:
            return

        delay = passed[published_to] - (midnight + trip.stops[published_to].seconds)
        next_stop = published_to + 1
    elif prediction is None or delay is None:
        if not last_stop_changed:
            return

        # Only the last stop: times at others would be taken for its delay too.
        passed, delay = {}, None
        next_stop = published_to
    else:
        next_stop = max(published_from, prediction.next_stop_index.get(trip.trip_id, 0))

    passed_stops = [index for index in range(published_from, min(next_stop, published_to + 1)) if index in passed]
    coming_stops = list(range(next_stop, published_to + 1))
    if not passed_stops and not coming_stops:
        return

    entity = message.entity.add()
    entity.id = f"{trip.trip_id}-{service_day:%Y%m%d}"
    update = entity.trip_update
    update.trip.trip_id = trip.trip_id
    update.trip.route_id = trip.route_id or chain.route_id
    update.trip.start_date = f"{service_day:%Y%m%d}"
    update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.SCHEDULED
    if prediction is not None:
        update.vehicle.id = prediction.vehicle.vehicle_id
        if prediction.vehicle.label:
            update.vehicle.label = prediction.vehicle.label

    if delay is not None:
        update.delay = delay
    for index in passed_stops + coming_stops:
        stop = trip.stops[index]
        stop_time_update = update.stop_time_update.add()
        stop_time_update.stop_sequence = index - published_from + 1
        if index == published_to and last_stop_changed:
            # GTFS-RT wants the changed stop by its sequence, without stop_id.
            stop_time_update.stop_time_properties.assigned_stop_id = last_stop_id
        else:
            stop_time_update.stop_id = stop.stop_id

        if index in passed_stops:
            # Measured, not predicted: no uncertainty.
            for event in (stop_time_update.arrival, stop_time_update.departure):
                event.time = passed[index]
                event.uncertainty = 0
        elif delay is None:
            stop_time_update.schedule_relationship = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.NO_DATA
        else:
            stop_time_update.arrival.time = midnight + stop.seconds + delay
            stop_time_update.departure.time = midnight + stop.seconds + delay
