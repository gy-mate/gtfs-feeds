"""Builds a shape for each stop sequence. Each hop between two stops follows the first of: the OSM tracks chosen for
it, the feed's own shape where a regular trip runs it, the shortest path over OSM's tram tracks (read from
Overpass), a straight line."""

import datetime
import hashlib
import itertools
import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import networkx

from depot_trips_gtfs import overpass
from depot_trips_gtfs.gtfs import GtfsArchive, ShapePoint, Stop, TramFeed

logger = logging.getLogger(__name__)

# Every tram track with a part inside the area, then their nodes, whose tags tell where two tracks cross without a
# switch.
TRAM_TRACKS_QUERY = "area(%(area)d)->.area;way[railway=tram](area.area);out body;>;out body qt;"
# Overpass numbers the area of an OSM relation this much above it.
OVERPASS_RELATION_AREAS = 3_600_000_000

# An OSM route much longer than the straight line between two stops has found the wrong tracks.
OSM_DETOUR_FACTOR = 3
OSM_DETOUR_METRES = 300

# Budapest's tram tracks in OSM bend by at most 38° at a point, so a tram runs on through turns up to this. Turning
# back over a switch's other leg is the same turn the other way round: 180° less this, or more. Those between are
# tracks crossing. Tracks may also cross at a flatter angle than this: at an OSM railway_crossing, a tram only runs
# straight on.
SHARPEST_TURN_DEGREES = 50
# What each turning back counts as, so a route has as few as it can.
TURNING_BACK_METRES = 1000

# Trams keep to the right-hand track of a pair: a stretch with a parallel track this far to its right, and none to its
# left, counts as this many times its length. Short stretches on the left, such as up to a crossover, stay possible.
PARALLEL_TRACK_METRES = (2.5, 6)
PARALLEL_DEGREES = 11
LEFT_TRACK_FACTOR = 3

# A point this close to a track is on it. One farther off, such as a stop beside a double track, may belong to a track
# this much farther than the nearest, but each metre off a track costs as much as this many along it.
ON_TRACK_METRES = 1
OTHER_TRACK_METRES = 10
OFF_TRACK_COST = 10
# A shape leaves the track for a stop beside it at a right angle. One whose next point is more than this many times
# the stop's distance from the track away cuts across instead.
CUTTING_ACROSS_FACTOR = 2

# The two ends of a route in the graph of turns.
START, END = "start", "end"

# shape_dist_traveled is written to a tenth of a metre, so points closer than this at a joint would share a distance.
JOINT_SPACING_METRES = 0.5

# A stretch of track between two neighbouring points of an OSM way, as (lat, lon) each.
type Stretch = tuple[tuple[float, float], tuple[float, float]]

METRES_PER_DEGREE = 111_195


@dataclass(frozen=True)
class Anchor:
    """A point a hop's shape must pass (an OSM node, "node/<id>"), or a stretch of track it must run along, in either
    direction (an OSM way, "way/<id>"), and when it was chosen."""

    element: str
    chosen: datetime.datetime


class MissingOsmElementError(ValueError):
    """OSM has none of a chosen element, neither among the tracks nor when it was chosen."""


@dataclass(frozen=True)
class Course:
    """The stops a shape passes and, where known, the stop the tram comes from before the first or goes on to after the
    last: they tell which of several tracks it is on there."""

    stop_ids: tuple[str, ...]
    comes_from: str | None = None
    goes_on_to: str | None = None


@dataclass(frozen=True)
class Shape:
    shape_id: str
    points: list[ShapePoint]
    stop_distances: list[float]


class ShapeBuilder:
    def __init__(
        self,
        archive: GtfsArchive,
        feed: TramFeed,
        stops: dict[str, Stop],
        osm_area_relation: int,
        hints: Mapping[tuple[str, str], tuple[Anchor, ...]] | None = None,
        tracks_as_of: datetime.datetime | None = None,
    ) -> None:
        """hints: for a hop (from stop ID, to stop ID), the anchors its shape passes in order. tracks_as_of: when OSM's
        tracks are taken from (default: now)."""
        self.archive = archive
        self.feed = feed
        self.stops = stops
        self.osm_area_relation = osm_area_relation
        self.hints = hints or {}
        self.tracks_as_of = tracks_as_of
        # The hops of the shapes built that got a straight line, as OSM's tracks don't connect their stops.
        self.straight_hops: set[tuple[str, str]] = set()
        self._ways: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self._osm_tracks: networkx.Graph | None = None
        self._osm_turns: networkx.DiGraph | None = None
        self._osm_stretches = _StretchIndex(())

    def build(self, courses: Iterable[Course], shape_id_prefix: str) -> dict[Course, Shape]:
        courses = sorted(
            set(courses), key=lambda course: (course.stop_ids, course.comes_from or "", course.goes_on_to or "")
        )
        hops = {hop for course in courses for hop in itertools.pairwise(course.stop_ids)}
        templates = self._hop_templates(hops - self.hints.keys())
        feed_shapes = self.archive.shapes({shape_id for shape_id, _, _ in templates.values()})
        hinted = hops & self.hints.keys()
        if hinted:
            self._locate_lost_anchors(anchor for hop in hinted for anchor in self.hints[hop])

        pieces = {}
        sources = {"chosen tracks": 0, "feed": 0, "OSM": 0, "straight line": 0}
        for hop in sorted(hops):
            template = templates.get(hop)
            if hop in self.hints:
                pieces[hop] = self._hinted_piece(*hop, self.hints[hop])
                sources["chosen tracks"] += 1
            elif template is not None and template[0] in feed_shapes:
                shape_id, start, end = template
                pieces[hop] = self._with_stops_beside_track(_slice(feed_shapes[shape_id], start, end))
                sources["feed"] += 1
            else:
                route = self.way(*hop)
                pieces[hop] = _through(self._location(hop[0]), route, self._location(hop[1]))
                sources["OSM" if route else "straight line"] += 1
                if not route:
                    self.straight_hops.add(hop)

        logger.info("Shape hops: %s", ", ".join(f"{count} from {source}" for source, count in sources.items()))

        return {course: self._shape(course, pieces, shape_id_prefix) for course in courses}

    def way(self, from_id: str, to_id: str) -> list[tuple[float, float]]:
        """The track points of a tram's way between two stops over OSM's tracks; empty where they don't connect them."""
        ends = (from_id, to_id)
        if ends not in self._ways:
            self._ways[ends] = self._track_route(self._location(from_id), self._location(to_id))

        return self._ways[ends]

    def metres_off(self, way: list[tuple[float, float]], stop_id: str) -> float:
        """How far a stop is from a way over the tracks."""
        return _nearest_place(way, self._location(stop_id))[2]

    def _shape(self, course: Course, pieces: Mapping[tuple[str, str], list], shape_id_prefix: str) -> Shape:
        """The shape is named after its stops and, where it ends on another track than it would without the stop
        beyond, after that stop too."""
        hops = list(itertools.pairwise(course.stop_ids))
        drawn = [pieces[hop] for hop in hops]
        name = "-".join(course.stop_ids)
        if course.comes_from is not None:
            piece = self._piece_on_track_from(course.comes_from, *hops[0])
            if piece is not None:
                drawn[0] = piece
                name = f"{course.comes_from}>{name}"
        if course.goes_on_to is not None:
            piece = self._piece_on_track_to(*hops[-1], course.goes_on_to)
            if piece is not None:
                drawn[-1] = piece
                name = f"{name}>{course.goes_on_to}"

        digest = hashlib.sha1(name.encode()).hexdigest()[:12]

        return _joined(f"{shape_id_prefix}{digest}", self._location(course.stop_ids[0]), drawn)

    def _piece_on_track_to(self, from_id: str, last_id: str, beyond_id: str) -> list[tuple[float, float]] | None:
        """The last hop of a shape along the way to the stop beyond, as far as the last stop; None where that is the
        track the hop takes anyway, or its tracks are chosen."""
        way = self.way(from_id, beyond_id)
        if (from_id, last_id) in self.hints or not way:
            return None

        index, place, _ = _nearest_place(way, self._location(last_id))
        as_far = [*way[: index + 1], place]
        if _same_track(as_far, self.way(from_id, last_id)):
            return None

        return _through(self._location(from_id), as_far, self._location(last_id))

    def _piece_on_track_from(self, beyond_id: str, first_id: str, to_id: str) -> list[tuple[float, float]] | None:
        """The first hop of a shape along the way from the stop before it, from the first stop on."""
        way = self.way(beyond_id, to_id)
        if (first_id, to_id) in self.hints or not way:
            return None

        index, place, _ = _nearest_place(way, self._location(first_id))
        from_there = [place, *way[index + 1 :]]
        if _same_track(from_there, self.way(first_id, to_id)):
            return None

        return _through(self._location(first_id), from_there, self._location(to_id))

    def _hop_templates(self, hops: set[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, float, float]]:
        """For each hop, a regular trip that runs it: its shape and the distances of the hop's two stops."""
        templates = {}
        for trip_id, trip_stops in self.feed.trip_stops.items():
            shape_id = self.feed.trips[trip_id].shape_id
            if not shape_id:
                continue

            ids, distances = trip_stops.stop_ids, trip_stops.distances
            for index in range(len(ids) - 1):
                hop = (ids[index], ids[index + 1])
                if (
                    hop in hops
                    and hop not in templates
                    and not math.isnan(distances[index])
                    and not math.isnan(distances[index + 1])
                ):
                    templates[hop] = (shape_id, distances[index], distances[index + 1])

        return templates

    def _location(self, stop_id: str) -> tuple[float, float]:
        stop = self.stops[stop_id]

        return stop.lat, stop.lon

    def _hinted_piece(self, from_id: str, to_id: str, anchors: tuple[Anchor, ...]) -> list[tuple[float, float]]:
        """From one stop to the other through each anchor in turn. A way is run from whichever of its ends is nearer
        the point before it; the gaps between anchors are bridged over the tracks."""
        start, end = self._location(from_id), self._location(to_id)
        route: list[tuple[float, float]] = []
        reached = start
        for anchor in anchors:
            points = list(self._tracks().graph["elements"][anchor.element])
            if metres_between(*reached, *points[-1]) < metres_between(*reached, *points[0]):
                points.reverse()

            route += [*self._track_route(reached, points[0]), *points]
            reached = points[-1]

        return _through(start, [*route, *self._track_route(reached, end)], end)

    def _locate_lost_anchors(self, anchors: Iterable[Anchor]) -> None:
        """Put the elements the tracks lack, as they were not mapped yet or no longer are, among their elements: where
        OSM had them when they were chosen."""
        elements = self._tracks().graph["elements"]
        lost_by_time: dict[datetime.datetime, set[str]] = defaultdict(set)
        for anchor in anchors:
            if anchor.element not in elements:
                lost_by_time[anchor.chosen].add(anchor.element)

        for chosen, lost in sorted(lost_by_time.items()):
            logger.warning("OSM's tram tracks lack %s; using them as of %s", ", ".join(sorted(lost)), chosen)
            found = _elements_at(chosen, lost)
            missing = lost - found.keys()
            if missing:
                raise MissingOsmElementError(f"OSM had no {', '.join(sorted(missing))} at {chosen}")

            elements |= {element: found[element] for element in lost}

    def _with_stops_beside_track(self, piece: list[tuple[float, float]]) -> list[tuple[float, float]]:
        """The operator's shapes run along the track to a stop's place on it, then out to the stop and back. Where a
        shape starts or ends, it may lack that place, and cut across from the stop to the next bend: there the tracks
        lead to it."""
        start, end = piece[0], piece[-1]
        # The operator's shape may repeat the stop's own point.
        after_start = next((i for i, point in enumerate(piece) if not _coincide(start, point)), None)
        if after_start is not None and self._cuts_across(start, piece[after_start]):
            next_point = piece[after_start]
            piece = [*_through(start, self._track_route(start, next_point), next_point), *piece[after_start + 1 :]]

        before_end = next((i for i in reversed(range(len(piece))) if not _coincide(end, piece[i])), None)
        if before_end is not None and self._cuts_across(end, piece[before_end]):
            last_point = piece[before_end]
            piece = [*piece[:before_end], *_through(last_point, self._track_route(last_point, end), end)]

        return piece

    def _cuts_across(self, stop: tuple[float, float], next_point: tuple[float, float]) -> bool:
        """Whether a stop beside the track is joined to a point of it that isn't the nearest one."""
        self._track_turns()
        metres_off = min(_place_on(stop, *stretch)[1] for stretch in self._osm_stretches.around(stop))

        return metres_off > ON_TRACK_METRES and metres_between(*stop, *next_point) > metres_off * CUTTING_ACROSS_FACTOR

    def _track_route(self, start: tuple[float, float], end: tuple[float, float]) -> list[tuple[float, float]]:
        """The track points between two points along the shortest way a tram can go over OSM's tram tracks, from the
        place on the track beside the one to the place beside the other. It turns back over a switch only where it
        can't get there otherwise. Empty where the tracks don't connect the points, or only by a detour too long to be
        right."""
        turns = self._track_turns()
        longest = metres_between(*start, *end) * OSM_DETOUR_FACTOR + OSM_DETOUR_METRES
        self._link_ends(turns, start, end)
        try:
            for turning_back in (False, True):
                route = _shortest_route(turns, turning_back)
                if (
                    route is not None
                    and sum(metres_between(*a, *b) for a, b in itertools.pairwise((start, *route, end))) <= longest
                ):
                    return route
        finally:
            turns.remove_nodes_from((START, END))

        return []

    def _link_ends(self, turns: networkx.DiGraph, start: tuple[float, float], end: tuple[float, float]) -> None:
        """Link START and END to the stretches of track the two points are beside. A tram sets off either way, so it
        can turn back at an anchor, where two routes meet. Each link's places are where the points lie on the track."""
        from_stretches = _beside(turns, self._osm_stretches, start)
        to_stretches = _beside(turns, self._osm_stretches, end)
        links = []
        for beside in from_stretches:
            for following, turn in turns[beside.stretch].items():
                links.append((following, beside.cost + beside.metres_ahead, turn["turning_back"], (beside.place,)))
        # Two stretches may lead to the same one: the last link added stays, so the cheapest goes last.
        for following, metres, turning_back, places in sorted(links, key=lambda link: link[1], reverse=True):
            turns.add_edge(START, following, metres=metres, turning_back=turning_back, places=places)

        for beside in to_stretches:
            turns.add_edge(beside.stretch, END, metres=beside.cost + beside.metres_behind, places=(beside.place,))

        # Along one stretch, no track point lies between the two.
        between = [
            (first.cost + last.cost + last.metres_behind - first.metres_behind, (first.place, last.place))
            for first, last in itertools.product(from_stretches, to_stretches)
            if first.stretch == last.stretch and first.metres_behind <= last.metres_behind
        ]
        if between:
            metres, places = min(between)
            turns.add_edge(START, END, metres=metres, places=places)

    def _track_turns(self) -> networkx.DiGraph:
        """Which stretch of track a tram can go on to from which: each is a pair of neighbouring points, once in
        either direction, linked where a tram runs on from one to the other or turns back over a switch. A stretch's
        metres are its length, times LEFT_TRACK_FACTOR on the left-hand track of a pair. A link's metres are its first
        stretch's."""
        if self._osm_turns is not None:
            return self._osm_turns

        tracks = self._tracks()
        stretches = _StretchIndex(tracks.edges)
        turns = networkx.DiGraph()
        for a, b in tracks.to_directed().edges:
            factor = LEFT_TRACK_FACTOR if _on_left_track(a, b, stretches) else 1
            turns.add_node((a, b), metres=tracks.edges[a, b]["metres"] * factor)

        for a, b in list(turns.nodes):
            degrees_to = {c: _turn_degrees(a, b, c) for c in tracks[b] if c != a}
            if tracks.nodes[b].get("crossing") and degrees_to:
                straight_on = min(degrees_to, key=degrees_to.__getitem__)
                degrees_to = {straight_on: degrees_to[straight_on]}

            for c, degrees in degrees_to.items():
                turning_back = degrees >= 180 - SHARPEST_TURN_DEGREES
                if turning_back or degrees <= SHARPEST_TURN_DEGREES:
                    turns.add_edge((a, b), (b, c), metres=turns.nodes[a, b]["metres"], turning_back=turning_back)

        self._osm_turns = turns
        self._osm_stretches = stretches

        return turns

    def _tracks(self) -> networkx.Graph:
        if self._osm_tracks is None:
            area = OVERPASS_RELATION_AREAS + self.osm_area_relation
            self._osm_tracks = track_graph(overpass.ask(TRAM_TRACKS_QUERY % {"area": area}, self.tracks_as_of))

        return self._osm_tracks


def track_graph(osm_elements: Iterable[dict]) -> networkx.Graph:
    """The tracks as a graph of points, from Overpass's ways and their nodes. Ways meet where they share a node. The
    points of crossings are marked as such, and the graph knows the points of each OSM element ("node/<id>",
    "way/<id>")."""
    osm_elements = list(osm_elements)
    elements = _element_points(osm_elements)
    graph = networkx.Graph(elements=elements)
    for element in osm_elements:
        if element["type"] == "node" and element.get("tags", {}).get("railway") == "railway_crossing":
            graph.add_node((element["lat"], element["lon"]), crossing=True)

    # The servers list the ways in different orders; the graph is the same whichever answers.
    for way in sorted((element for element in osm_elements if element["type"] == "way"), key=lambda way: way["id"]):
        for a, b in itertools.pairwise(elements[f"way/{way['id']}"]):
            if a != b:
                graph.add_edge(a, b, metres=metres_between(*a, *b))

    return graph


def _element_points(osm_elements: Iterable[dict]) -> dict[str, tuple[tuple[float, float], ...]]:
    """The points, as (lat, lon), of Overpass's nodes and of the ways over them: "node/<id>" and "way/<id>"."""
    located: dict[int, tuple[float, float]] = {}
    nodes_by_way: dict[int, list[int]] = {}
    for element in osm_elements:
        if element["type"] == "node":
            located[element["id"]] = (element["lat"], element["lon"])
        elif element["type"] == "way":
            nodes_by_way[element["id"]] = element["nodes"]

    points: dict[str, tuple[tuple[float, float], ...]] = {f"node/{node}": (point,) for node, point in located.items()}
    points |= {f"way/{way}": tuple(located[node] for node in nodes) for way, nodes in nodes_by_way.items()}

    return points


def _elements_at(moment: datetime.datetime, elements: Iterable[str]) -> dict[str, tuple[tuple[float, float], ...]]:
    """Where OSM had these elements at a time, by their "node/<id>" or "way/<id>"."""
    selected = "".join(f"{kind}({number});" for kind, number in (element.split("/") for element in sorted(elements)))

    return _element_points(overpass.ask(f"({selected});(._;>;);out body;", moment))


def _through(
    start: tuple[float, float], route: Iterable[tuple[float, float]], end: tuple[float, float]
) -> list[tuple[float, float]]:
    """From start along the route to end, leaving out points that all but coincide with the one before."""
    piece = [start]
    for point in route:
        if not _coincide(piece[-1], point):
            piece.append(point)

    if len(piece) > 1 and _coincide(piece[-1], end):
        piece.pop()

    return [*piece, end]


def _nearest_place(
    way: list[tuple[float, float]], point: tuple[float, float]
) -> tuple[int, tuple[float, float], float]:
    """The place on a way nearest a point: the index of the way's point before it, where it is, and the metres to it."""
    places = []
    for index, (a, b) in enumerate(itertools.pairwise(way)):
        if a == b:
            continue

        share, metres_off = _place_on(point, a, b)
        places.append((metres_off, index, _along(a, b, share)))

    if not places:
        return 0, way[0], metres_between(*way[0], *point)

    metres_off, index, place = min(places)

    return index, place, metres_off


def _same_track(one: list[tuple[float, float]], other: list[tuple[float, float]]) -> bool:
    """Whether two ways run along the same track from end to end."""
    return (
        bool(one and other)
        and all(_nearest_place(other, point)[2] <= ON_TRACK_METRES for point in one)
        and all(_nearest_place(one, point)[2] <= ON_TRACK_METRES for point in other)
    )


def _coincide(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return metres_between(*a, *b) < JOINT_SPACING_METRES


def _slice(points: list[ShapePoint], start: float, end: float) -> list[tuple[float, float]]:
    """The stretch of a shape between two distances: its own points as they are, between two cut points."""
    first, last = _point_at(points, start), _point_at(points, end)
    inside = [(point.lat, point.lon) for point in points if start < point.distance < end]
    if inside and metres_between(*first, *inside[0]) < JOINT_SPACING_METRES:
        inside = inside[1:]
    if inside and metres_between(*inside[-1], *last) < JOINT_SPACING_METRES:
        inside = inside[:-1]

    return [first, *inside, last]


def _point_at(points: list[ShapePoint], distance: float) -> tuple[float, float]:
    for earlier, later in zip(points, points[1:], strict=False):
        if earlier.distance <= distance <= later.distance:
            span = later.distance - earlier.distance
            fraction = 0.0 if span == 0 else (distance - earlier.distance) / span

            return (
                earlier.lat + (later.lat - earlier.lat) * fraction,
                earlier.lon + (later.lon - earlier.lon) * fraction,
            )

    closest = min(points, key=lambda point: abs(point.distance - distance))

    return (closest.lat, closest.lon)


def _joined(shape_id: str, start: tuple[float, float], pieces: list[list[tuple[float, float]]]) -> Shape:
    coordinates = [start]
    stop_distances = [0.0]
    travelled = 0.0

    for piece in pieces:
        for index, point in enumerate(piece[1:]):
            metres = metres_between(*coordinates[-1], *point)
            # Where two pieces meet, the new one may start on the old one's last point. Points the operator's own
            # shape repeats are kept as they are.
            if index == 0 and metres < JOINT_SPACING_METRES:
                continue

            travelled += metres
            coordinates.append(point)
        stop_distances.append(travelled)

    points = []
    travelled = 0.0
    for index, (lat, lon) in enumerate(coordinates):
        if index:
            travelled += metres_between(*coordinates[index - 1], lat, lon)
        points.append(ShapePoint(lat, lon, travelled))

    return Shape(shape_id, points, stop_distances)


def _shortest_route(turns: networkx.DiGraph, turning_back: bool) -> list[tuple[float, float]] | None:
    """The track points from START to END, their places on the track included, turning back over switches or not; None
    where there is no way."""

    def metres(_from: object, _to: object, link: dict) -> float | None:
        if not link.get("turning_back"):
            return link["metres"]

        return link["metres"] + TURNING_BACK_METRES if turning_back else None

    try:
        path = networkx.shortest_path(turns, START, END, weight=metres)
    except networkx.NetworkXNoPath, networkx.NodeNotFound:
        return None

    stretches = path[1:-1]
    if not stretches:
        return list(turns.edges[START, END]["places"])

    return [
        *turns.edges[START, stretches[0]]["places"],
        *(stretch_start for stretch_start, _ in stretches),
        *turns.edges[stretches[-1], END]["places"],
    ]


class _StretchIndex:
    """Finds the stretches of track around a point without looking at all of them."""

    CELL_METRES = 50

    def __init__(self, stretches: Iterable[Stretch]) -> None:
        self._by_cell: dict[tuple[int, int], list[Stretch]] = defaultdict(list)
        self._all = list(stretches)
        for a, b in self._all:
            (north_a, east_a), (north_b, east_b) = self._cell(a), self._cell(b)
            for north in range(min(north_a, north_b), max(north_a, north_b) + 1):
                for east in range(min(east_a, east_b), max(east_a, east_b) + 1):
                    self._by_cell[(north, east)].append((a, b))

    def around(self, point: tuple[float, float]) -> set[Stretch]:
        """Every stretch within CELL_METRES of the point, and some farther ones; all of them where none is near."""
        north, east = self._cell(point)
        found = {
            stretch
            for d_north, d_east in itertools.product((-1, 0, 1), repeat=2)
            for stretch in self._by_cell.get((north + d_north, east + d_east), ())
        }
        if any(_place_on(point, *stretch)[1] + OTHER_TRACK_METRES <= self.CELL_METRES for stretch in found):
            return found

        return set(self._all)

    def _cell(self, point: tuple[float, float]) -> tuple[int, int]:
        lat, lon = point
        # Longitude degrees shorten away from the equator; a whole degree's cosine keeps the grid regular.
        lon_metres = METRES_PER_DEGREE * math.cos(math.radians(round(lat)))

        return int(lat * METRES_PER_DEGREE // self.CELL_METRES), int(lon * lon_metres // self.CELL_METRES)


def _on_left_track(a: tuple[float, float], b: tuple[float, float], stretches: _StretchIndex) -> bool:
    """Whether the stretch from a to b is the left-hand track of a pair: a parallel one to its right, none to its
    left."""
    middle = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    nearest, farthest = PARALLEL_TRACK_METRES
    on_right = False
    for c, d in stretches.around(middle):
        degrees = _degrees_between(a, b, c, d)
        if min(degrees, 180 - degrees) > PARALLEL_DEGREES:
            continue

        share, metres_off = _place_on(middle, c, d)
        if not nearest <= metres_off <= farthest:
            continue

        if _is_left_of(_along(c, d, share), a, b):
            return False

        on_right = True

    return on_right


@dataclass(frozen=True)
class _Beside:
    """A stretch of track a point is beside: the point's place on it, the metres along it before and after that place,
    as the turns count them, and the cost of the point being off it."""

    stretch: Stretch
    place: tuple[float, float]
    cost: float
    metres_behind: float
    metres_ahead: float


def _beside(turns: networkx.DiGraph, stretches: _StretchIndex, point: tuple[float, float]) -> list[_Beside]:
    """The stretches of the track nearest the point, in either direction, and, for a point off the tracks such as a
    stop, of those little farther from it: a stop may stand between two tracks."""
    found = []
    for a, b in stretches.around(point):
        for stretch in ((a, b), (b, a)):
            share, metres_off = _place_on(point, *stretch)
            metres = turns.nodes[stretch]["metres"]
            place, cost = _along(*stretch, share), metres_off * OFF_TRACK_COST
            found.append((metres_off, _Beside(stretch, place, cost, metres * share, metres * (1 - share))))

    nearest = min(metres_off for metres_off, _ in found)
    farthest = nearest + (OTHER_TRACK_METRES if nearest > ON_TRACK_METRES else ON_TRACK_METRES)

    return sorted((beside for metres_off, beside in found if metres_off <= farthest), key=lambda beside: beside.stretch)


def _place_on(point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The place on the stretch from a to b nearest the point: its share of the way from a, and the metres to it."""
    scale = math.cos(math.radians(a[0]))
    east, north = (b[1] - a[1]) * scale, b[0] - a[0]
    along = ((point[1] - a[1]) * scale * east + (point[0] - a[0]) * north) / (east**2 + north**2)
    share = min(max(along, 0.0), 1.0)

    return share, metres_between(*point, *_along(a, b, share))


def _along(a: tuple[float, float], b: tuple[float, float], share: float) -> tuple[float, float]:
    """The point this share of the way from a to b."""
    return a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share


def _turn_degrees(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    """How far the way from a over b to c turns at b: 0 straight on, 180 back the way it came."""
    return _degrees_between(a, b, b, c)


def _degrees_between(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]
) -> float:
    """The angle between the directions from a to b and from c to d: 0 the same, 180 opposite."""
    scale = math.cos(math.radians(b[0]))
    first = math.atan2(b[0] - a[0], (b[1] - a[1]) * scale)
    second = math.atan2(d[0] - c[0], (d[1] - c[1]) * scale)

    return abs(math.degrees(math.remainder(second - first, math.tau)))


def _is_left_of(point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> bool:
    """Whether the point lies to the left of the way from a to b."""
    return (b[1] - a[1]) * (point[0] - a[0]) > (b[0] - a[0]) * (point[1] - a[1])


def metres_between(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    mean_latitude = math.radians((lat_a + lat_b) / 2)
    north = math.radians(lat_b - lat_a) * 6_371_000
    east = math.radians(lon_b - lon_a) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)
