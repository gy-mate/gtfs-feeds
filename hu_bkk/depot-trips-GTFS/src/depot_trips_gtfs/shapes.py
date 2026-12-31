"""Builds a shape for each stop sequence. Each hop between two stops follows the first of: the OSM tracks chosen for
it, the feed's own shape where a regular trip runs it, the shortest path over OSM's tram tracks (fetched from
QLever), a straight line."""

import hashlib
import itertools
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import httpx
import networkx

from depot_trips_gtfs.gtfs import GtfsArchive, ShapePoint, Stop, TramFeed

logger = logging.getLogger(__name__)

QLEVER_OSM_URL = "https://qlever.dev/api/osm-planet"
# The waits before asking QLever again: with each try's timeout, well within the build job's half hour.
QLEVER_RETRY_SECONDS = (15, 30, 60, 120)
# The tram tracks within the area, joined at query time: QLever's OSM build no longer keeps which elements an area
# contains (ogc:sfContains). Each way comes with its nodes' IDs as "<position>:<node ID>", one per point of its WKT, with
# an x after those where two tracks cross without a switch.
TRAM_TRACKS_QUERY = """
PREFIX osmkey: <https://www.openstreetmap.org/wiki/Key:>
PREFIX osmrel: <https://www.openstreetmap.org/relation/>
PREFIX osmway: <https://www.openstreetmap.org/way/>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX spatialSearch: <https://qlever.cs.uni-freiburg.de/spatialSearch/>
SELECT ?way ?wkt (GROUP_CONCAT(?member; separator=" ") AS ?nodes) WHERE {
  ?way osmkey:railway "tram" ;
       geo:hasGeometry/geo:asWKT ?wkt ;
       osmway:member ?entry .
  ?entry osmway:member_id ?node ;
         osmway:member_pos ?position .
  OPTIONAL {
    ?node osmkey:railway "railway_crossing" .
    BIND("x" AS ?crossing)
  }
  BIND(CONCAT(STR(?position), ":", REPLACE(STR(?node), "^.*/", ""), COALESCE(?crossing, "")) AS ?member)
  SERVICE spatialSearch: {
    _:config spatialSearch:algorithm spatialSearch:libspatialjoin ;
             spatialSearch:left ?wkt ;
             spatialSearch:right ?area ;
             spatialSearch:joinType spatialSearch:within .
    { osmrel:%(area_relation)d geo:hasGeometry/geo:asWKT ?area . }
  }
}
GROUP BY ?way ?wkt
"""
USER_AGENT = "depot-trips-gtfs (https://github.com/gy-mate/gtfs-feeds)"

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
    direction (an OSM way, "way/<id>"). Its points, as (lat, lon), are those it had when it was chosen."""

    element: str
    points: tuple[tuple[float, float], ...]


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
    ) -> None:
        """hints: for a hop (from stop ID, to stop ID), the anchors its shape passes in order."""
        self.archive = archive
        self.feed = feed
        self.stops = stops
        self.osm_area_relation = osm_area_relation
        self.hints = hints or {}
        self._osm_tracks: networkx.Graph | None = None
        self._osm_turns: networkx.DiGraph | None = None
        self._osm_stretches = _StretchIndex(())

    def build(self, stop_sequences: list[tuple[str, ...]], shape_id_prefix: str) -> dict[tuple[str, ...], Shape]:
        hops = {hop for sequence in stop_sequences for hop in zip(sequence, sequence[1:], strict=False)}
        templates = self._hop_templates(hops - self.hints.keys())
        feed_shapes = self.archive.shapes({shape_id for shape_id, _, _ in templates.values()})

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
                start, end = self._location(hop[0]), self._location(hop[1])
                route = self._track_route(start, end)
                pieces[hop] = _through(start, route, end)
                sources["OSM" if route else "straight line"] += 1

        logger.info("Shape hops: %s", ", ".join(f"{count} from {source}" for source, count in sources.items()))

        shapes = {}
        for sequence in sorted(set(stop_sequences)):
            digest = hashlib.sha1("-".join(sequence).encode()).hexdigest()[:12]
            shapes[sequence] = _joined(f"{shape_id_prefix}{digest}", sequence, pieces, self.stops)

        return shapes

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
            points = list(self._current_points(anchor))
            if metres_between(*reached, *points[-1]) < metres_between(*reached, *points[0]):
                points.reverse()

            route += [*self._track_route(reached, points[0]), *points]
            reached = points[-1]

        return _through(start, [*route, *self._track_route(reached, end)], end)

    def _current_points(self, anchor: Anchor) -> tuple[tuple[float, float], ...]:
        """Where OSM has the anchor's element now, so it meets the tracks around it: they get redrawn. The points it
        had when chosen where the tracks lack it."""
        tracks = self._tracks()
        current = tracks.graph.get("elements", {}).get(anchor.element)
        if current is not None:
            return current

        if tracks.number_of_nodes() > 0:
            logger.warning("OSM's tram tracks no longer have %s; using the points stored for it", anchor.element)

        return anchor.points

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
        turns = self._track_turns()
        if turns.number_of_nodes() == 0:
            return False

        metres_off = min(_place_on(stop, *stretch)[1] for stretch in self._osm_stretches.around(stop))

        return metres_off > ON_TRACK_METRES and metres_between(*stop, *next_point) > metres_off * CUTTING_ACROSS_FACTOR

    def _track_route(self, start: tuple[float, float], end: tuple[float, float]) -> list[tuple[float, float]]:
        """The track points between two points along the shortest way a tram can go over OSM's tram tracks, from the
        place on the track beside the one to the place beside the other. It turns back over a switch only where it
        can't get there otherwise. Empty where the tracks can't be read, don't connect the points, or only by a detour
        too long to be right."""
        turns = self._track_turns()
        if turns.number_of_nodes() == 0:
            return []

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
        if self._osm_tracks is not None:
            return self._osm_tracks

        try:
            response = _ask_qlever(TRAM_TRACKS_QUERY % {"area_relation": self.osm_area_relation})
        except httpx.HTTPError as error:
            logger.warning("No OSM tram tracks from QLever (%s); hops no regular trip runs get straight lines", error)
            self._osm_tracks = networkx.Graph()
            return self._osm_tracks

        graph = track_graph(
            (binding["way"]["value"], binding["wkt"]["value"], binding["nodes"]["value"])
            for binding in response.json()["results"]["bindings"]
        )
        if graph.number_of_nodes() == 0:
            logger.warning(
                "QLever found no OSM tram tracks in relation %d; hops no regular trip runs get straight lines",
                self.osm_area_relation,
            )

        self._osm_tracks = graph

        return graph


def _ask_qlever(query: str) -> httpx.Response:
    """QLever's answer to a query over its OSM data, asked again after a while when it is busy or can't be reached.
    Raises the last try's error."""
    for wait_seconds in (*QLEVER_RETRY_SECONDS, None):
        try:
            response = httpx.post(
                QLEVER_OSM_URL,
                data={"query": query},
                headers={"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT},
                timeout=120,
            )
            response.raise_for_status()

            return response
        except httpx.HTTPError as error:
            refused = isinstance(error, httpx.HTTPStatusError) and not (
                error.response.status_code == httpx.codes.TOO_MANY_REQUESTS or error.response.is_server_error
            )
            if refused or wait_seconds is None:
                raise

            logger.info("QLever didn't answer (%s); asking again in %d s", error, wait_seconds)
            time.sleep(wait_seconds)

    raise AssertionError("the last try returns or raises")


def track_graph(ways: Iterable[tuple[str, str, str]]) -> networkx.Graph:
    """The tracks as a graph of points, from each way's URI, its WKT and its nodes ("<position>:<node ID>", one per
    point, with an x after a crossing's). Ways meet where they share an OSM node: QLever may write one node's
    coordinates a 7th decimal apart in two ways, so each node keeps the coordinates of the first way it appears in.
    The points of crossings are marked as such, and the graph knows the points of each OSM element ("node/<id>",
    "way/<id>")."""
    graph = networkx.Graph()
    elements: dict[str, tuple[tuple[float, float], ...]] = {}
    graph.graph["elements"] = elements
    located: dict[int, tuple[float, float]] = {}
    for way_uri, wkt, members in ways:
        way = f"way/{way_uri.rsplit('/', 1)[-1]}"
        coordinates = [
            (round(float(lat), 7), round(float(lon), 7)) for lon, lat in re.findall(r"(-?[\d.]+) (-?[\d.]+)", wkt)
        ]
        nodes = sorted(
            (int(position), int(node_id), crossing == "x")
            for position, node_id, crossing in re.findall(r"(\d+):(\d+)(x?)", members)
        )
        node_ids = [node_id for _, node_id, _ in nodes]
        if len(node_ids) != len(coordinates):
            logger.warning("OSM %s has %d points but %d nodes; leaving it out", way, len(coordinates), len(node_ids))
            continue

        points = [located.setdefault(node_id, point) for node_id, point in zip(node_ids, coordinates, strict=True)]
        graph.add_nodes_from(
            (point, {"crossing": crossing}) for point, (_, _, crossing) in zip(points, nodes, strict=True)
        )
        elements[way] = tuple(points)
        elements.update((f"node/{node_id}", (point,)) for point, node_id in zip(points, node_ids, strict=True))
        for a, b in zip(points, points[1:], strict=False):
            if a != b:
                graph.add_edge(a, b, metres=metres_between(*a, *b))

    return graph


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


def _joined(shape_id: str, sequence: tuple[str, ...], pieces: dict, stops: dict[str, Stop]) -> Shape:
    first = stops[sequence[0]]
    coordinates = [(first.lat, first.lon)]
    stop_distances = [0.0]
    travelled = 0.0

    for hop in zip(sequence, sequence[1:], strict=False):
        for index, point in enumerate(pieces[hop][1:]):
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
