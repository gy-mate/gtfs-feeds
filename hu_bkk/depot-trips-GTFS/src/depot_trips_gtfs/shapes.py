"""Builds a shape for each stop sequence. Each hop between two stops follows the first of: the OSM tracks chosen for
it, the feed's own shape where a regular trip runs it, the shortest path over OSM's tram tracks (fetched from
QLever), a straight line."""

import hashlib
import itertools
import logging
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import httpx
import networkx

from depot_trips_gtfs.gtfs import GtfsArchive, ShapePoint, Stop, TramFeed

logger = logging.getLogger(__name__)

QLEVER_OSM_URL = "https://qlever.dev/api/osm-planet"
# The tram tracks within the area, joined at query time: QLever's OSM build no longer keeps which elements an area
# contains (ogc:sfContains). Each way comes with its nodes' IDs as "<position>:<node ID>", one per point of its WKT.
TRAM_TRACKS_QUERY = """
PREFIX osmkey: <https://www.openstreetmap.org/wiki/Key:>
PREFIX osmrel: <https://www.openstreetmap.org/relation/>
PREFIX osmway: <https://www.openstreetmap.org/way/>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX spatialSearch: <https://qlever.cs.uni-freiburg.de/spatialSearch/>
SELECT ?wkt (GROUP_CONCAT(?member; separator=" ") AS ?nodes) WHERE {
  ?way osmkey:railway "tram" ;
       geo:hasGeometry/geo:asWKT ?wkt ;
       osmway:member ?entry .
  ?entry osmway:member_id ?node ;
         osmway:member_pos ?position .
  BIND(CONCAT(STR(?position), ":", REPLACE(STR(?node), "^.*/", "")) AS ?member)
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
# tracks crossing.
SHARPEST_TURN_DEGREES = 50
# What each turning back counts as, so a route has as few as it can.
TURNING_BACK_METRES = 1000

# A point this close to a track is on it. One farther off, such as a stop beside a double track, may belong to a track
# this much farther than the nearest, but each metre off a track costs as much as this many along it.
ON_TRACK_METRES = 1
OTHER_TRACK_METRES = 10
OFF_TRACK_COST = 10

# The two ends of a route in the graph of turns.
START, END = "start", "end"

# shape_dist_traveled is written to a tenth of a metre, so points closer than this at a joint would share a distance.
JOINT_SPACING_METRES = 0.5

# A point a hop's shape must pass (an OSM node), or a stretch of track it must run along (an OSM way's points, in
# either direction), as (lat, lon).
type Anchor = tuple[tuple[float, float], ...]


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
                pieces[hop] = _slice(feed_shapes[shape_id], start, end)
                sources["feed"] += 1
            else:
                pieces[hop] = self._osm_piece(*hop)
                sources["straight line" if len(pieces[hop]) == 2 else "OSM"] += 1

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

    def _osm_piece(self, from_id: str, to_id: str) -> list[tuple[float, float]]:
        start, end = self.stops[from_id], self.stops[to_id]

        return [
            (start.lat, start.lon),
            *self._track_route((start.lat, start.lon), (end.lat, end.lon)),
            (end.lat, end.lon),
        ]

    def _hinted_piece(self, from_id: str, to_id: str, anchors: tuple[Anchor, ...]) -> list[tuple[float, float]]:
        """From one stop to the other through each anchor in turn. A way is run from whichever of its ends is nearer
        the point before it; the gaps between anchors are bridged over the tracks."""
        start, end = self.stops[from_id], self.stops[to_id]
        piece = [(start.lat, start.lon)]
        for anchor in (*anchors, ((end.lat, end.lon),)):
            points = list(anchor)
            if metres_between(*piece[-1], *points[-1]) < metres_between(*piece[-1], *points[0]):
                points.reverse()

            for point in (*self._track_route(piece[-1], points[0]), *points):
                if metres_between(*piece[-1], *point) >= JOINT_SPACING_METRES:
                    piece.append(point)

        if len(piece) == 1:
            piece.append((end.lat, end.lon))

        return piece

    def _track_route(self, start: tuple[float, float], end: tuple[float, float]) -> list[tuple[float, float]]:
        """The track points between two points along the shortest way a tram can go over OSM's tram tracks. It turns
        back over a switch only where it can't get there otherwise. None where the tracks can't be read, don't connect
        the points, or only by a detour too long to be right."""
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
        can turn back at an anchor, where two routes meet."""
        from_stretches, to_stretches = _beside(turns, start), _beside(turns, end)
        for beside in from_stretches:
            for following in list(turns.successors(beside.stretch)):
                turns.add_edge(START, following, metres=beside.cost + beside.metres_ahead)
        for beside in to_stretches:
            turns.add_edge(beside.stretch, END, metres=beside.cost + beside.metres_behind)

        # Along one stretch, no track point lies between the two.
        between = [
            first.cost + last.cost + last.metres_behind - first.metres_behind
            for first, last in itertools.product(from_stretches, to_stretches)
            if first.stretch == last.stretch and first.metres_behind <= last.metres_behind
        ]
        if between:
            turns.add_edge(START, END, metres=min(between))

    def _track_turns(self) -> networkx.DiGraph:
        """Which stretch of track a tram can go on to from which: each is a pair of neighbouring points, once in
        either direction, linked where a tram runs on from one to the other or turns back over a switch. A link's
        metres are its first stretch's."""
        if self._osm_turns is not None:
            return self._osm_turns

        tracks = self._tracks()
        turns = networkx.DiGraph()
        for a, b in tracks.to_directed().edges:
            turns.add_node((a, b))
            for c in tracks[b]:
                degrees = _turn_degrees(a, b, c)
                turning_back = degrees >= 180 - SHARPEST_TURN_DEGREES
                if c != a and (turning_back or degrees <= SHARPEST_TURN_DEGREES):
                    turns.add_edge((a, b), (b, c), metres=tracks.edges[a, b]["metres"], turning_back=turning_back)

        self._osm_turns = turns

        return turns

    def _tracks(self) -> networkx.Graph:
        if self._osm_tracks is not None:
            return self._osm_tracks

        try:
            response = httpx.post(
                QLEVER_OSM_URL,
                data={"query": TRAM_TRACKS_QUERY % {"area_relation": self.osm_area_relation}},
                headers={"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT},
                timeout=120,
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            logger.warning("No OSM tram tracks from QLever (%s); hops no regular trip runs get straight lines", error)
            self._osm_tracks = networkx.Graph()
            return self._osm_tracks

        graph = track_graph(
            (binding["wkt"]["value"], binding["nodes"]["value"]) for binding in response.json()["results"]["bindings"]
        )
        if graph.number_of_nodes() == 0:
            logger.warning(
                "QLever found no OSM tram tracks in relation %d; hops no regular trip runs get straight lines",
                self.osm_area_relation,
            )

        self._osm_tracks = graph

        return graph


def track_graph(ways: Iterable[tuple[str, str]]) -> networkx.Graph:
    """The tracks as a graph of points, from each way's WKT and its nodes ("<position>:<node ID>", one per point).
    Ways meet where they share an OSM node: QLever may write one node's coordinates a 7th decimal apart in two ways,
    so each node keeps the coordinates of the first way it appears in."""
    graph = networkx.Graph()
    located: dict[int, tuple[float, float]] = {}
    for wkt, members in ways:
        coordinates = [
            (round(float(lat), 7), round(float(lon), 7)) for lon, lat in re.findall(r"(-?[\d.]+) (-?[\d.]+)", wkt)
        ]
        node_ids = [
            int(node_id) for _, node_id in sorted(tuple(map(int, member.split(":"))) for member in members.split())
        ]
        if len(node_ids) != len(coordinates):
            logger.warning("An OSM way has %d points but %d nodes; leaving it out", len(coordinates), len(node_ids))
            continue

        points = [located.setdefault(node_id, point) for node_id, point in zip(node_ids, coordinates, strict=True)]
        for a, b in zip(points, points[1:], strict=False):
            if a != b:
                graph.add_edge(a, b, metres=metres_between(*a, *b))

    return graph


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
    """The track points from START to END, turning back over switches or not; None where there is no way."""

    def metres(_from: object, _to: object, link: dict) -> float | None:
        if not link.get("turning_back"):
            return link["metres"]

        return link["metres"] + TURNING_BACK_METRES if turning_back else None

    try:
        stretches = networkx.shortest_path(turns, START, END, weight=metres)[1:-1]
    except networkx.NetworkXNoPath, networkx.NodeNotFound:
        return None

    return [stretch_start for stretch_start, _ in stretches]


@dataclass(frozen=True)
class _Beside:
    """A stretch of track a point is beside: the metres along it before and after the point's place on it, and the
    cost of the point being off it."""

    stretch: tuple[tuple[float, float], tuple[float, float]]
    cost: float
    metres_behind: float
    metres_ahead: float


def _beside(turns: networkx.DiGraph, point: tuple[float, float]) -> list[_Beside]:
    """The stretches of the track nearest the point and, for a point off the tracks such as a stop, of those little
    farther from it: a stop may stand between two tracks."""
    found = []
    for a, b in turns.nodes:
        share, metres_off = _place_on(point, a, b)
        metres = metres_between(*a, *b)
        found.append((metres_off, _Beside((a, b), metres_off * OFF_TRACK_COST, metres * share, metres * (1 - share))))

    nearest = min(metres_off for metres_off, _ in found)
    farthest = nearest + (OTHER_TRACK_METRES if nearest > ON_TRACK_METRES else ON_TRACK_METRES)

    return [beside for metres_off, beside in found if metres_off <= farthest]


def _place_on(point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The place on the stretch from a to b nearest the point: its share of the way from a, and the metres to it."""
    scale = math.cos(math.radians(a[0]))
    east, north = (b[1] - a[1]) * scale, b[0] - a[0]
    along = ((point[1] - a[1]) * scale * east + (point[0] - a[0]) * north) / (east**2 + north**2)
    share = min(max(along, 0.0), 1.0)

    return share, metres_between(*point, a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share)


def _turn_degrees(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    """How far the way from a over b to c turns at b: 0 straight on, 180 back the way it came."""
    scale = math.cos(math.radians(b[0]))
    before = math.atan2(b[0] - a[0], (b[1] - a[1]) * scale)
    after = math.atan2(c[0] - b[0], (c[1] - b[1]) * scale)

    return abs(math.degrees(math.remainder(after - before, math.tau)))


def metres_between(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    mean_latitude = math.radians((lat_a + lat_b) / 2)
    north = math.radians(lat_b - lat_a) * 6_371_000
    east = math.radians(lon_b - lon_a) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)
