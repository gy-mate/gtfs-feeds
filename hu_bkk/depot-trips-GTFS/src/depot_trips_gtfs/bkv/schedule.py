"""Turns the sheet's depot runs into trips on the BKK services that run the sheet's timetable variant, or, where BKK's
feed has no such service, on the services of their line that run on the sheet's day."""

import itertools
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace

from depot_trips_gtfs.bkv.depots import PublishingRules
from depot_trips_gtfs.bkv.sheet import Activity, Chain, DepotSheet, SheetRow
from depot_trips_gtfs.gtfs import TramFeed, Trip
from depot_trips_gtfs.paths import PathFinder, Resolution, RunEnds, TramNetwork, UnknownStopError
from depot_trips_gtfs.realtime.predict import NextTrip
from depot_trips_gtfs.shapes import Course

logger = logging.getLogger(__name__)

# A vehicle's regular trip and its depot run meet within this layover.
LAYOVER_SECONDS = 20 * 60
SERVICE_ID_PREFIX = r"[A-Z]\d{5}"


@dataclass(frozen=True)
class RunTrip:
    """One sheet row on one service: its whole path and times, and which part passengers may use."""

    trip_id: str
    row: SheetRow
    stop_ids: tuple[str, ...]
    times: tuple[int, ...]
    published_from: int | None
    published_to: int | None
    # The line it is published under: the one it is performed as, where BKK's feed has it.
    route_id: str | None = None
    # Whether its path is one the paths file gives, ends included.
    path_decided: bool = False
    # The stop of the vehicle's regular trip before the run's first or after its last, where it tells the run's track.
    comes_from: str | None = None
    goes_on_to: str | None = None

    @property
    def published_route_id(self) -> str:
        return self.route_id or self.row.route_id

    @property
    def published(self) -> bool:
        return self.published_from is not None

    @property
    def published_part(self) -> slice:
        """The stops and times passengers may use, for a published trip."""
        if self.published_from is None or self.published_to is None:
            raise ValueError(f"{self.trip_id} isn't published")

        return slice(self.published_from, self.published_to + 1)

    @property
    def course(self) -> Course:
        """What the shape of a published trip follows."""
        return Course(
            self.stop_ids[self.published_part],
            self.comes_from if self.published_from == 0 else None,
            self.goes_on_to if self.published_to == len(self.stop_ids) - 1 else None,
        )

    def without_stop(self, index: int) -> RunTrip:
        """Without a stop between its ends; the times at the others stay."""
        published_from, published_to = self.published_from, self.published_to
        if published_from is not None and index < published_from:
            published_from -= 1
        if published_to is not None and index <= published_to:
            published_to -= 1

        return replace(
            self,
            stop_ids=(*self.stop_ids[:index], *self.stop_ids[index + 1 :]),
            times=(*self.times[:index], *self.times[index + 1 :]),
            published_from=published_from,
            published_to=published_to,
        )

    def with_end(self, stop_id: str, last: bool) -> RunTrip:
        """With another stop as its last, or as its first."""
        return replace(self, stop_ids=(*self.stop_ids[:-1], stop_id) if last else (stop_id, *self.stop_ids[1:]))


@dataclass(frozen=True)
class RegularTripLink:
    """The vehicle's regular trip just before a pull-in or just after a pull-out."""

    trip_id: str
    stop_id: str
    scheduled_seconds: int
    same_vehicle_number: bool


@dataclass
class ChainOnService:
    service_id: str
    chain: Chain
    link: RegularTripLink | None
    trips: list[RunTrip] = field(default_factory=list)
    # The passenger runs whose path isn't settled; without a resolution where an end is no stop the feed has.
    unsettled: list[tuple[SheetRow, Resolution | None]] = field(default_factory=list)

    @property
    def meeting_row(self) -> SheetRow:
        """The run that meets the vehicle's regular trip."""
        return _meeting_row(self.chain)


def chains_on_services(
    sheet: DepotSheet,
    feed: TramFeed,
    network: TramNetwork,
    finder: PathFinder,
    rules: PublishingRules,
    running: set[str] | None = None,
) -> list[ChainOnService]:
    """The sheet's chains on the BKK services that run its variants; only those in `running`, when given (e.g. the
    services of the sheet's own day)."""
    trips_by_line = defaultdict(list)
    for trip in feed.trips.values():
        block = trip.block_parts
        if running is not None and trip.service_id not in running:
            continue

        if block is not None and trip.trip_id in feed.trip_stops:
            trips_by_line[(trip.service_id, block[1])].append(trip)

    services_by_route_variant = _services_by_route_variant(sheet, trips_by_line)
    # On the sheet's own day, a run whose timetable BKK's feed doesn't have goes on its line's services of that day.
    days_services_by_line = defaultdict(list)
    if running is not None:
        for service_id, line in sorted(trips_by_line):
            days_services_by_line[line].append(service_id)

    instances = []
    for chain in sheet.chains_with_passengers:
        services = services_by_route_variant.get(_service_key(chain.rows[0])) or days_services_by_line.get(
            chain.route_id, []
        )
        if not services:
            continue

        rows = chain.rows_for_predictions
        resolved: list[Resolution | None] = []
        unsettled: list[tuple[SheetRow, Resolution | None]] = []
        for row in rows:
            try:
                resolution = finder.resolve(
                    row.from_code,
                    row.from_name,
                    row.to_code,
                    row.to_name,
                    row.end_seconds - row.start_seconds,
                    row.route_metres,
                )
            except UnknownStopError as error:
                logger.warning("Leaving out %s %s → %s: %s", row.route_id, row.from_name, row.to_name, error)
                resolved.append(None)
                if row.carries_passengers:
                    unsettled.append((row, None))
                continue

            resolved.append(resolution)
            if row.carries_passengers and resolution.status in ("ambiguous", "no_path"):
                unsettled.append((row, resolution))

        links = {
            service_id: _link(chain, trips_by_line.get((service_id, chain.route_id), []), feed, network)
            for service_id in services
        }
        if running is not None:
            # All of them run on the day, but the run happens once: on its vehicle's service.
            services = [_service_of_the_run(chain, links)]

        for service_id in services:
            link = links[service_id]
            instance = ChainOnService(service_id, chain, link, unsettled=unsettled)
            for row, resolution in zip(rows, resolved, strict=True):
                if resolution is None:
                    continue

                stop_ids = resolution.stop_ids
                times = _interpolated_times(stop_ids, row.start_seconds, row.end_seconds, network)
                published_from, published_to = (
                    _published_range(stop_ids, row.activity, rules) if row.carries_passengers else (None, None)
                )
                instance.trips.append(
                    RunTrip(
                        _trip_id(service_id, row),
                        row,
                        stop_ids,
                        times,
                        published_from,
                        published_to,
                        route_id=_published_route_id(row, feed),
                        path_decided=resolution.status == "override",
                    )
                )

            instances.append(instance)

    _log_variants_without_services(sheet, services_by_route_variant, set(days_services_by_line))

    return instances


def next_trips(feed: TramFeed, running: set[str], stop_ids: set[str]) -> list[NextTrip]:
    """What the trams go on with after their trips to one of the stops: the next trip of the same block, on the services
    in `running`. A block's last trip has none."""
    trips_by_block = defaultdict(list)
    for trip in feed.trips.values():
        block = trip.block_parts
        if block is not None and trip.service_id in running and trip.trip_id in feed.trip_stops:
            timetable, line, vehicle_number, sequence = block
            trips_by_block[(trip.service_id, timetable, line, vehicle_number)].append((sequence, trip.trip_id))

    return [
        NextTrip(trip_id, next_trip_id, feed.trip_stops[next_trip_id].departures[0])
        for trips in trips_by_block.values()
        for (_, trip_id), (_, next_trip_id) in itertools.pairwise(sorted(trips))
        if feed.trip_stops[trip_id].stop_ids[-1] in stop_ids
    ]


def _service_of_the_run(chain: Chain, links: dict[str, RegularTripLink | None]) -> str:
    """Of the services running on one day, the one a chain's run belongs to: where its own vehicle meets it, else where
    any of the line's vehicles does, else the first; among equals, where the meeting is nearest in time."""
    meeting_seconds = chain.rows[-1].end_seconds if chain.activity == "GF" else chain.rows[0].start_seconds

    def rank(service_id: str) -> tuple[int, int, str]:
        link = links[service_id]
        if link is None:
            return 2, 0, service_id

        return (0 if link.same_vehicle_number else 1), abs(link.scheduled_seconds - meeting_seconds), service_id

    return min(links, key=rank)


def run_ends(row: SheetRow) -> RunEnds:
    """What the path finder needs of a run."""
    return RunEnds(
        row.from_code, row.from_name, row.to_code, row.to_name, row.end_seconds - row.start_seconds, row.route_metres
    )


type ServiceKey = tuple[str, str, str | None]


def _service_key(row: SheetRow) -> ServiceKey:
    """What picks a run's BKK services: its line, its variant, and its timetable (MR száma) where the sheet has one."""
    return row.route_id, row.variant, row.timetable_number


def _services_by_route_variant(sheet: DepotSheet, trips_by_line: dict) -> dict[ServiceKey, list[str]]:
    """The services of each route's blocks whose service_id carries the run's timetable variant (MR típ + Nap-típ),
    and starts with its MR száma where the sheet gives one."""
    wanted = {_service_key(row) for row in sheet.rows}
    services = defaultdict(set)
    for (service_id, line), _ in trips_by_line.items():
        for key in wanted:
            route_id, variant, timetable_number = key
            if line != route_id:
                continue

            if timetable_number is not None:
                matches = service_id.startswith(timetable_number + variant)
            else:
                matches = re.match(SERVICE_ID_PREFIX + re.escape(variant), service_id) is not None

            if matches:
                services[key].add(service_id)

    return {key: sorted(service_ids) for key, service_ids in services.items()}


def _log_variants_without_services(sheet: DepotSheet, services_by_route_variant: dict, lines_running: set[str]) -> None:
    """Each of the sheet's variants no service runs: its runs go on the line's services of the day where the line runs
    (BKV's sheets can name another timetable than BKK's feed, as line 4/6's from 11 Dec 2026), else they're left out."""
    missing = sorted({_service_key(row) for row in sheet.rows} - set(services_by_route_variant), key=str)
    for route_id, variant, timetable_number in missing:
        timetable = f" (timetable {timetable_number})" if timetable_number else ""
        outcome = (
            "they run on the line's services of the day instead"
            if route_id in lines_running
            else "its depot runs are left out"
        )
        logger.warning("No service of line %s runs the sheet's variant %s%s; %s", route_id, variant, timetable, outcome)


def _published_route_id(row: SheetRow, feed: TramFeed) -> str:
    """The line the run is performed as (Tev. visz.), where BKK's feed has it, else the sheet's own line."""
    return row.published_route_id if row.published_route_id in feed.routes else row.route_id


def _meeting_row(chain: Chain) -> SheetRow:
    return chain.rows[-1] if chain.activity == "GF" else chain.rows[0]


def _link(chain: Chain, line_trips: list[Trip], feed: TramFeed, network: TramNetwork) -> RegularTripLink | None:
    """The regular trip a pull-out leads into, or a pull-in follows, among the vehicle's block line's trips. The
    first that meets the run of: the vehicle and line the run is performed as (Tev. forgsz., Tev. visz.); the same
    Forg. szám; that line; any."""
    meeting_row = _meeting_row(chain)
    if chain.activity == "GF":
        meeting_name, meeting_seconds = meeting_row.to_name, meeting_row.end_seconds
    else:
        meeting_name, meeting_seconds = meeting_row.from_name, meeting_row.start_seconds

    run_vehicle_number = meeting_row.run_vehicle_number or chain.vehicle_number
    run_route_id = meeting_row.published_route_id

    def meets(trip: Trip) -> tuple[int, str, int] | None:
        trip_stops = feed.trip_stops[trip.trip_id]
        if chain.activity == "GF":
            stop_id, seconds = trip_stops.stop_ids[0], trip_stops.departures[0]
            wait = seconds - meeting_seconds
        else:
            stop_id, seconds = trip_stops.stop_ids[-1], trip_stops.arrivals[-1]
            wait = meeting_seconds - seconds

        if network.stops[stop_id].name != meeting_name or not 0 <= wait <= LAYOVER_SECONDS:
            return None

        return wait, stop_id, seconds

    def vehicle_of(trip: Trip) -> str | None:
        block = trip.block_parts

        return block[2] if block is not None else None

    tiers = (
        (True, lambda trip: vehicle_of(trip) == run_vehicle_number and trip.route_id == run_route_id),
        (True, lambda trip: vehicle_of(trip) == chain.vehicle_number),
        (False, lambda trip: trip.route_id == run_route_id),
        (False, lambda trip: True),
    )
    for same_vehicle_number, wanted in tiers:
        candidates = []
        for trip in line_trips:
            if not wanted(trip):
                continue

            meeting = meets(trip)
            if meeting is not None:
                candidates.append((meeting, trip))

        if candidates:
            (_, stop_id, seconds), trip = min(candidates, key=lambda candidate: candidate[0][0])

            return RegularTripLink(trip.trip_id, stop_id, seconds, same_vehicle_number)

    return None


def _interpolated_times(stop_ids: tuple[str, ...], start: int, end: int, network: TramNetwork) -> tuple[int, ...]:
    """Times at each stop between the run's start and end, in proportion to the trams' running times."""
    hop_seconds = [network.hop_seconds(a, b) for a, b in zip(stop_ids, stop_ids[1:], strict=False)]
    total = sum(hop_seconds)
    times = [start]
    elapsed = 0.0
    for seconds in hop_seconds:
        elapsed += seconds
        times.append(start + round((end - start) * elapsed / total) if total else start)

    times[-1] = end

    return tuple(times)


def _published_range(
    stop_ids: tuple[str, ...], activity: Activity, rules: PublishingRules
) -> tuple[int | None, int | None]:
    """The stops passengers may use. A pull-out starts after the last non-public stop it passes, a pull-in ends before
    the first; neither starts or ends at a closed depot gate, unless the gate lets this pull-in's passengers off.
    None when fewer than two stops remain."""
    first, last = 0, len(stop_ids) - 1
    non_public = [index for index, stop_id in enumerate(stop_ids) if stop_id in rules.non_public_stops]
    if non_public and activity == "GF":
        first = non_public[-1] + 1
    elif non_public:
        last = non_public[0] - 1

    if first <= last and stop_ids[first] in rules.closed_gates:
        first += 1

    alights_at_gate = (
        activity == "FG" and last > first and rules.pull_in_alights_at_gate(stop_ids[last], stop_ids[last - 1])
    )
    if first <= last and stop_ids[last] in rules.closed_gates and not alights_at_gate:
        last -= 1

    if last - first < 1:
        return None, None

    return first, last


def _trip_id(service_id: str, row: SheetRow) -> str:
    return f"{service_id}_{trip_suffix(row)}"


def trip_suffix(row: SheetRow) -> str:
    """What follows the service_id in a run's trip_id: its activity, line, vehicle and start, and _N without
    passengers."""
    kind = "" if row.carries_passengers else "_N"

    return f"{row.activity}_{row.route_id}_{row.vehicle_number}_{clock_digits(row.start_seconds)}{kind}"


def clock_digits(seconds: int) -> str:
    hours, minutes = divmod(seconds // 60, 60)

    return f"{hours:02}{minutes:02}"
