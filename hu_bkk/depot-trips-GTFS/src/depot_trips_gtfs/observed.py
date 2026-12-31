"""Follows vehicles through recorded GTFS-Realtime snapshots: where they stay, how they get between a stay and their
passenger trips, and how well a planned path fits the tracks they drew."""

import logging
import math
import sys
from array import array
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import networkx
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs import overpass
from depot_trips_gtfs.gtfs import Stop
from depot_trips_gtfs.paths import TramNetwork
from depot_trips_gtfs.shapes import metres_between

logger = logging.getLogger(__name__)

type LatLon = tuple[float, float]

VEHICLE_POSITIONS_PATTERN = "VehiclePositions-*.pb"
ALERTS_PATTERN = "Alerts-*.pb"
EARTH_RADIUS_METRES = 6_371_000

# A vehicle that moves less than this for at least this long is staying somewhere: parked in a depot, or stabled.
STAY_RADIUS_METRES = 80
STAY_SECONDS = 30 * 60

# A trip ends at the last sample this close to its last stop, and starts at the first this close to its first.
TRIP_END_METRES = 80

# A planned path fits a track when nearly all the track's samples lie this close to it ...
MATCH_DISTANCE_METRES = 35
MATCH_PERCENTILE = 0.95
# ... and nearly all of the path between the track's two ends lies this close to the track.
COVERAGE_METRES = 40
MATCH_COVERAGE = 0.9

# A path may bridge where the vehicle ran unseen, but keeps to the stops it was seen passing where it can.
OFF_TRACK_COST_FACTOR = 10

DENSIFY_METRES = 10
COVERAGE_STEP_METRES = 25
FAR_METRES = 500
GRID_CELL_METRES = 50

# Effects of an alert that close tracks or move a line off them.
TRACK_EFFECTS = frozenset({"NO_SERVICE", "DETOUR", "MODIFIED_SERVICE", "STOP_MOVED"})


@dataclass
class Timeline:
    """One vehicle's samples in time order, with its trip and route ids empty while it runs no trip."""

    vehicle_id: str
    timestamps: array = field(default_factory=lambda: array("q"))
    lats: array = field(default_factory=lambda: array("d"))
    lons: array = field(default_factory=lambda: array("d"))
    trip_ids: list[str] = field(default_factory=list)
    route_ids: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.timestamps)

    def position(self, index: int) -> LatLon:
        return self.lats[index], self.lons[index]

    def samples(self, first: int, last: int) -> list[tuple[int, LatLon]]:
        return [(self.timestamps[index], self.position(index)) for index in range(first, last + 1)]

    def append(self, timestamp: int, lat: float, lon: float, trip_id: str, route_id: str) -> None:
        self.timestamps.append(timestamp)
        self.lats.append(lat)
        self.lons.append(lon)
        self.trip_ids.append(trip_id)
        self.route_ids.append(route_id)


@dataclass(frozen=True)
class ObservedAlert:
    alert_id: str
    header: str
    effect: str
    route_ids: frozenset[str]
    stop_ids: frozenset[str]
    periods: tuple[tuple[int | None, int | None], ...]
    first_seen: int
    last_seen: int

    def active_during(self, start: int, end: int) -> bool:
        """Whether the alert was in the feed, and in one of its active periods, at some time between the two."""
        if end < self.first_seen or start > self.last_seen:
            return False

        if not self.periods:
            return True

        return any(
            (period_start is None or period_start <= end) and (period_end is None or period_end >= start)
            for period_start, period_end in self.periods
        )


@dataclass(frozen=True)
class Stay:
    """Samples `first` to `last` of a timeline at one place. Where the vehicle dropped out of the feed, its last
    sample is a stay it was not seen leaving; where it came back elsewhere, its first is one it was not seen reaching.
    """

    first: int
    last: int
    lat: float
    lon: float
    arrival_seen: bool = True
    departure_seen: bool = True

    @property
    def seen(self) -> bool:
        return self.arrival_seen and self.departure_seen


@dataclass(frozen=True)
class Leg:
    """How a vehicle got from its last passenger trip to a stay (`into_stay`), or from a stay to its first trip:
    samples `first` to `last`, with the trip at the far end."""

    into_stay: bool
    trip_id: str
    route_id: str
    first: int
    last: int
    stay: Stay


@dataclass(frozen=True)
class Fit:
    """How well a path fits a track: the distance of the track's samples to the path at the match percentile, the
    share of the path between the track's ends lying close to the track, and the share of the path the track spans."""

    percentile_metres: float
    coverage: float
    spanned: float

    @property
    def matches(self) -> bool:
        return self.percentile_metres <= MATCH_DISTANCE_METRES and self.coverage >= MATCH_COVERAGE

    @property
    def score(self) -> float:
        """Lower is better: a few metres off is worth less than a stretch of the path the track never ran."""
        return self.percentile_metres + 200 * (1 - self.coverage)


def read_vehicle_positions(snapshot_dir: Path, keep_route: Callable[[str], bool]) -> dict[str, Timeline]:
    """Timelines of the vehicles that ran a trip of a kept route at least once, from every VehiclePositions snapshot
    in the directory, oldest first by file name. A sample repeating a vehicle's last timestamp is dropped."""
    files = sorted(snapshot_dir.glob(VEHICLE_POSITIONS_PATTERN))
    if not files:
        raise FileNotFoundError(f"No {VEHICLE_POSITIONS_PATTERN} snapshots in {snapshot_dir}")

    timelines: dict[str, Timeline] = {}
    kept_vehicle_ids = set()

    for count, path in enumerate(files, start=1):
        message = _parsed(path)
        if message is None:
            continue

        for entity in message.entity:
            if not entity.HasField("vehicle") or not entity.vehicle.HasField("position"):
                continue

            position = entity.vehicle
            vehicle_id = position.vehicle.id
            if not vehicle_id:
                continue

            timestamp = position.timestamp or message.header.timestamp
            timeline = timelines.get(vehicle_id)
            if timeline is None:
                timeline = timelines[vehicle_id] = Timeline(sys.intern(vehicle_id))
            elif timestamp <= timeline.timestamps[-1]:
                continue

            route_id = sys.intern(position.trip.route_id)
            timeline.append(
                timestamp,
                position.position.latitude,
                position.position.longitude,
                sys.intern(position.trip.trip_id),
                route_id,
            )
            if route_id and keep_route(route_id):
                kept_vehicle_ids.add(vehicle_id)

        if count % 1000 == 0:
            logger.info("Read %d of %d VehiclePositions snapshots", count, len(files))

    return {vehicle_id: timelines[vehicle_id] for vehicle_id in sorted(kept_vehicle_ids)}


def read_alerts(snapshot_dir: Path) -> list[ObservedAlert]:
    """Every alert of the Alerts snapshots in the directory, as last seen, with when it was first and last seen."""
    seen: dict[str, tuple[int, int, gtfs_realtime_pb2.Alert]] = {}
    for path in sorted(snapshot_dir.glob(ALERTS_PATTERN)):
        message = _parsed(path)
        if message is None:
            continue

        timestamp = message.header.timestamp
        for entity in message.entity:
            if entity.HasField("alert"):
                first_seen = seen[entity.id][0] if entity.id in seen else timestamp
                seen[entity.id] = (first_seen, timestamp, entity.alert)

    alerts = []
    for alert_id, (first_seen, last_seen, alert) in sorted(seen.items()):
        alerts.append(
            ObservedAlert(
                alert_id=alert_id,
                header=_hungarian_or_first(alert.header_text),
                effect=gtfs_realtime_pb2.Alert.Effect.Name(alert.effect),
                route_ids=frozenset(entity.route_id for entity in alert.informed_entity if entity.route_id),
                stop_ids=frozenset(entity.stop_id for entity in alert.informed_entity if entity.stop_id),
                periods=tuple((period.start or None, period.end or None) for period in alert.active_period),
                first_seen=first_seen,
                last_seen=last_seen,
            )
        )

    return alerts


def find_stays(
    timeline: Timeline, radius_metres: float = STAY_RADIUS_METRES, seconds: int = STAY_SECONDS
) -> list[Stay]:
    """Where the vehicle stayed within the radius for at least that long, and where it dropped out of the feed for
    that long and came back elsewhere."""
    stays = []
    index = 0
    while index < len(timeline):
        anchor = timeline.position(index)
        last = index
        while last + 1 < len(timeline) and metres_between(*anchor, *timeline.position(last + 1)) <= radius_metres:
            last += 1

        if timeline.timestamps[last] - timeline.timestamps[index] >= seconds:
            lats = timeline.lats[index : last + 1]
            lons = timeline.lons[index : last + 1]
            stays.append(Stay(index, last, sum(lats) / len(lats), sum(lons) / len(lons)))
            index = last + 1
            continue

        if index + 1 < len(timeline) and timeline.timestamps[index + 1] - timeline.timestamps[index] >= seconds:
            stays.append(Stay(index, index, *timeline.position(index), departure_seen=False))
            stays.append(Stay(index + 1, index + 1, *timeline.position(index + 1), arrival_seen=False))

        index += 1

    return stays


def legs_around_stays(
    timeline: Timeline,
    stays: Sequence[Stay],
    trip_ends: Callable[[str], tuple[LatLon, LatLon] | None],
    max_seconds: int,
) -> list[Leg]:
    """For each stay, the leg from the vehicle's last trip before it and the leg to its first trip after it, where
    that trip runs before the previous or next stay. `trip_ends` gives a trip's first and last stop, or None for a
    trip it doesn't know, whose legs are left out.

    A leg starts at the last sample near the trip's last stop, as the trip id may linger after the trip ends, and
    ends at the first sample near the next trip's first stop, as a trip id may be set while still in the depot."""
    legs = []
    for position, stay in enumerate(stays):
        earliest = stays[position - 1].last if position else 0
        latest = stays[position + 1].first if position + 1 < len(stays) else len(timeline) - 1

        before = next((i for i in range(stay.first, earliest - 1, -1) if timeline.trip_ids[i]), None)
        if before is not None and stay.arrival_seen:
            leg = _leg_from_trip(timeline, stay, timeline.trip_ids[before], earliest, trip_ends)
            if leg is not None and timeline.timestamps[leg.last] - timeline.timestamps[leg.first] <= max_seconds:
                legs.append(leg)

        after = next((i for i in range(stay.last + 1, latest + 1) if timeline.trip_ids[i]), None)
        if after is not None and stay.departure_seen:
            leg = _leg_to_trip(timeline, stay, timeline.trip_ids[after], latest, trip_ends)
            if leg is not None and timeline.timestamps[leg.last] - timeline.timestamps[leg.first] <= max_seconds:
                legs.append(leg)

    return legs


def split_at_gaps(samples: Sequence[tuple[int, LatLon]], max_gap_seconds: int) -> list[list[LatLon]]:
    """A track as the pieces the vehicle was seen along: a new piece starts after each gap longer than the limit."""
    pieces: list[list[LatLon]] = []
    previous_timestamp = None
    for timestamp, point in samples:
        if previous_timestamp is None or timestamp - previous_timestamp > max_gap_seconds:
            pieces.append([])
        pieces[-1].append(point)
        previous_timestamp = timestamp

    return pieces


def fit(pieces: Sequence[Sequence[LatLon]], path: Sequence[LatLon]) -> Fit:
    """How well the path fits a track seen in pieces. Only the stretches of the path each piece spans are checked
    for coverage, so a stretch the vehicle ran unseen counts neither for nor against the path."""
    points = [point for piece in pieces for point in piece]
    if not points or len(path) < 2:
        return Fit(math.inf, 0.0, 0.0)

    plane = LocalPlane(*path[0])
    path_samples = _densified([plane.xy(*point) for point in path], DENSIFY_METRES)
    total = path_samples[-1][2]
    path_index = PointIndex([(x, y) for x, y, _ in path_samples])

    distances = []
    spans = []
    for piece in pieces:
        alongs_close_by = []
        for point in piece:
            nearest = path_index.nearest(*plane.xy(*point), FAR_METRES)
            if nearest is None:
                distances.append(FAR_METRES)
                continue

            metres, sample = nearest
            distances.append(metres)
            if metres <= COVERAGE_METRES:
                alongs_close_by.append(path_samples[sample][2])

        if alongs_close_by:
            spans.append((min(alongs_close_by), max(alongs_close_by)))

    if not spans or total == 0:
        return Fit(_percentile(distances, MATCH_PERCENTILE), 0.0, 0.0)

    track_index = _index_of_pieces(pieces, plane)
    step = max(1, round(COVERAGE_STEP_METRES / DENSIFY_METRES))
    spanned_samples = [
        sample for sample in path_samples[::step] if any(start <= sample[2] <= end for start, end in spans)
    ]
    covered = sum(1 for x, y, _ in spanned_samples if track_index.nearest(x, y, COVERAGE_METRES) is not None)

    return Fit(
        percentile_metres=_percentile(distances, MATCH_PERCENTILE),
        coverage=covered / len(spanned_samples) if spanned_samples else 0.0,
        spanned=_union_length(spans) / total,
    )


def stops_near_track(
    stops: Mapping[str, Stop], stop_ids: Iterable[str], pieces: Sequence[Sequence[LatLon]], metres: float
) -> set[str]:
    """The stops of `stop_ids` that lie within `metres` of a piece of the track."""
    points = [point for piece in pieces for point in piece]
    if not points:
        return set()

    plane = LocalPlane(*points[0])
    index = _index_of_pieces(pieces, plane)

    return {
        stop_id
        for stop_id in stop_ids
        if stop_id in stops and index.nearest(*plane.xy(stops[stop_id].lat, stops[stop_id].lon), metres) is not None
    }


def path_along_track(
    network: TramNetwork,
    pieces: Sequence[Sequence[LatLon]],
    sources: Sequence[str],
    targets: Sequence[str],
    metres: float,
) -> tuple[str, ...] | None:
    """The fastest path from a source to a target, where hops between stops more than `metres` from the track cost
    many times their running time: the stops the vehicle passed, in the order the network's directed hops allow,
    bridged where it ran unseen. Gates may only be the path's ends."""
    near = stops_near_track(network.stops, network.graph.nodes, pieces, metres)
    endpoints = set(sources) | set(targets)

    def seconds_preferring_the_track(from_id: str, to_id: str, edge: dict) -> float | None:
        for stop_id in (from_id, to_id):
            if stop_id in network.gate_stop_ids and stop_id not in endpoints:
                return None

        on_track = (from_id in near or from_id in endpoints) and (to_id in near or to_id in endpoints)

        return edge["seconds"] * (1 if on_track else OFF_TRACK_COST_FACTOR)

    present_sources = [source for source in sources if source in network.graph]
    if not present_sources:
        return None

    seconds_by_stop, paths = networkx.multi_source_dijkstra(
        network.graph, present_sources, weight=seconds_preferring_the_track
    )
    reached = [target for target in targets if target in seconds_by_stop]
    if not reached:
        return None

    best = min(reached, key=lambda target: (seconds_by_stop[target], target))

    return tuple(paths[best])


def _index_of_pieces(pieces: Sequence[Sequence[LatLon]], plane: LocalPlane) -> PointIndex:
    samples = []
    for piece in pieces:
        if piece:
            samples.extend((x, y) for x, y, _ in _densified([plane.xy(*point) for point in piece], DENSIFY_METRES))

    return PointIndex(samples)


def _union_length(spans: Sequence[tuple[float, float]]) -> float:
    length = 0.0
    reach = -math.inf
    for start, end in sorted(spans):
        if end > reach:
            length += end - max(start, reach)
            reach = end

    return length


class Area:
    """Ground drawn by the outer rings of an OSM area."""

    def __init__(self, rings: Sequence[Sequence[LatLon]]) -> None:
        self.rings = [ring for ring in rings if len(ring) >= 3]
        first = self.rings[0][0] if self.rings else (0.0, 0.0)
        self.plane = LocalPlane(*first)
        self._rings_xy = [[self.plane.xy(*point) for point in ring] for ring in self.rings]

    def contains(self, point: LatLon, buffer_metres: float = 0.0) -> bool:
        """Whether the point lies inside the area, or within the buffer of its edge."""
        x, y = self.plane.xy(*point)
        for ring in self._rings_xy:
            if _inside(x, y, ring) or (buffer_metres and _distance_to_ring(x, y, ring) <= buffer_metres):
                return True

        return False


def fetch_osm_areas(osm_ids: Iterable[str]) -> dict[str, Area]:
    """The areas OSM has now for ways and multipolygon relations ("way/<id>", "relation/<id>")."""
    wanted = sorted(set(osm_ids))
    if not wanted:
        return {}

    selected = "".join(f"{kind}({number});" for kind, number in (osm_id.split("/") for osm_id in wanted))
    areas = {}
    for element in overpass.ask(f"({selected});out geom;"):
        outlines = (
            [element]
            if element["type"] == "way"
            else [member for member in element["members"] if member["type"] == "way" and member["role"] == "outer"]
        )
        lines = [[(point["lat"], point["lon"]) for point in outline["geometry"]] for outline in outlines]
        area = Area(_closed_rings(lines))
        if area.rings:
            areas[f"{element['type']}/{element['id']}"] = area

    missing = set(wanted) - set(areas)
    if missing:
        logger.warning("No area in OSM for %s", ", ".join(sorted(missing)))

    return areas


def _closed_rings(lines: Iterable[Sequence[LatLon]]) -> list[list[LatLon]]:
    """The rings that lines form where they share their ends, in whichever direction each is drawn. Lines that don't
    close are left out."""
    left = [list(line) for line in lines]
    rings = []
    while left:
        ring = left.pop()
        while ring[0] != ring[-1]:
            following = next((line for line in left if ring[-1] in (line[0], line[-1])), None)
            if following is None:
                break

            left.remove(following)
            ring += (following if following[0] == ring[-1] else following[::-1])[1:]

        if ring[0] == ring[-1]:
            rings.append(ring)

    return rings


class LocalPlane:
    """Metres east and north of a reference point: flat enough across a city."""

    def __init__(self, lat: float, lon: float) -> None:
        self.lat = lat
        self.lon = lon
        self.east_scale = math.cos(math.radians(lat)) * EARTH_RADIUS_METRES

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        return math.radians(lon - self.lon) * self.east_scale, math.radians(lat - self.lat) * EARTH_RADIUS_METRES


class PointIndex:
    """Points of a plane in square cells, so the nearest one to a position is found without comparing them all."""

    def __init__(self, points: Sequence[tuple[float, float]]) -> None:
        self.points = points
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        for index, (x, y) in enumerate(points):
            self.cells[self._cell(x, y)].append(index)

    def nearest(self, x: float, y: float, within: float) -> tuple[float, int] | None:
        """The distance to the nearest point and its index, if one lies within the distance."""
        column, row = self._cell(x, y)
        best: tuple[float, int] | None = None
        for ring in range(math.ceil(within / GRID_CELL_METRES) + 1):
            if best is not None and (ring - 1) * GRID_CELL_METRES > best[0]:
                break

            for cell in _ring(column, row, ring):
                for index in self.cells.get(cell, ()):
                    point_x, point_y = self.points[index]
                    metres = math.hypot(point_x - x, point_y - y)
                    if metres <= within and (best is None or metres < best[0]):
                        best = (metres, index)

        return best

    @staticmethod
    def _cell(x: float, y: float) -> tuple[int, int]:
        return math.floor(x / GRID_CELL_METRES), math.floor(y / GRID_CELL_METRES)


def _ring(column: int, row: int, ring: int) -> Iterable[tuple[int, int]]:
    if ring == 0:
        yield column, row
        return

    for offset in range(-ring, ring + 1):
        yield column + offset, row - ring
        yield column + offset, row + ring
    for offset in range(-ring + 1, ring):
        yield column - ring, row + offset
        yield column + ring, row + offset


def _inside(x: float, y: float, ring: Sequence[tuple[float, float]]) -> bool:
    inside = False
    for (x_a, y_a), (x_b, y_b) in zip(ring, [*ring[1:], ring[0]], strict=True):
        if (y_a > y) != (y_b > y) and x < x_a + (y - y_a) * (x_b - x_a) / (y_b - y_a):
            inside = not inside

    return inside


def _distance_to_ring(x: float, y: float, ring: Sequence[tuple[float, float]]) -> float:
    return min(_distance_to_segment(x, y, a, b) for a, b in zip(ring, [*ring[1:], ring[0]], strict=True))


def _distance_to_segment(x: float, y: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    (x_a, y_a), (x_b, y_b) = a, b
    length_squared = (x_b - x_a) ** 2 + (y_b - y_a) ** 2
    share = 0.0 if length_squared == 0 else ((x - x_a) * (x_b - x_a) + (y - y_a) * (y_b - y_a)) / length_squared
    share = min(1.0, max(0.0, share))

    return math.hypot(x - (x_a + share * (x_b - x_a)), y - (y_a + share * (y_b - y_a)))


def _densified(points: Sequence[tuple[float, float]], step: float) -> list[tuple[float, float, float]]:
    """Points at most `step` apart along the polyline, each with its distance along it."""
    samples = [(points[0][0], points[0][1], 0.0)]
    along = 0.0
    for (x_a, y_a), (x_b, y_b) in zip(points, points[1:], strict=False):
        length = math.hypot(x_b - x_a, y_b - y_a)
        pieces = max(1, math.ceil(length / step))
        for piece in range(1, pieces + 1):
            fraction = piece / pieces
            samples.append((x_a + (x_b - x_a) * fraction, y_a + (y_b - y_a) * fraction, along + length * fraction))
        along += length

    return samples


def _percentile(values: Sequence[float], share: float) -> float:
    ordered = sorted(values)

    return ordered[min(len(ordered) - 1, max(0, math.ceil(share * len(ordered)) - 1))]


def _leg_from_trip(
    timeline: Timeline,
    stay: Stay,
    trip_id: str,
    earliest: int,
    trip_ends: Callable[[str], tuple[LatLon, LatLon] | None],
) -> Leg | None:
    ends = trip_ends(trip_id)
    if ends is None:
        return None

    last_stop = ends[1]
    for index in range(stay.first, earliest - 1, -1):
        if (
            timeline.trip_ids[index] == trip_id
            and metres_between(*timeline.position(index), *last_stop) <= TRIP_END_METRES
        ):
            return Leg(True, trip_id, timeline.route_ids[index], index, stay.first, stay)

    return None


def _leg_to_trip(
    timeline: Timeline,
    stay: Stay,
    trip_id: str,
    latest: int,
    trip_ends: Callable[[str], tuple[LatLon, LatLon] | None],
) -> Leg | None:
    ends = trip_ends(trip_id)
    if ends is None:
        return None

    first_stop = ends[0]
    for index in range(stay.last, latest + 1):
        if (
            timeline.trip_ids[index] == trip_id
            and metres_between(*timeline.position(index), *first_stop) <= TRIP_END_METRES
        ):
            return Leg(False, trip_id, timeline.route_ids[index], stay.last, index, stay)

    return None


def _parsed(path: Path) -> gtfs_realtime_pb2.FeedMessage | None:
    message = gtfs_realtime_pb2.FeedMessage()
    try:
        message.ParseFromString(path.read_bytes())
    except DecodeError:
        logger.warning("Skipping %s: not a GTFS-Realtime feed", path.name)
        return None

    return message


def _hungarian_or_first(text: gtfs_realtime_pb2.TranslatedString) -> str:
    translations = list(text.translation)
    for translation in translations:
        if translation.language in ("hu", ""):
            return translation.text

    return translations[0].text if translations else ""
