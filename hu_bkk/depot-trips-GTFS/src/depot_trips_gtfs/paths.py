"""Finds the stops a depot run passes, over the tracks the feed's own tram trips use."""

import logging
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Literal

import networkx
import yaml

from depot_trips_gtfs.gtfs import Stop, TramFeed

logger = logging.getLogger(__name__)

# A depot gate, or a stop no tram trip serves, joins the tram stops near it, along tracks without regular service:
# its nearest stop and those little further, so a path can't jump past a stop between the gate and the line.
DEPOT_JOIN_RADIUS_METRES = 700
DEPOT_JOIN_BEYOND_NEAREST_METRES = 200
OFF_NETWORK_TRACK = "tracks without regular service"
DEPOT_TRACK_SPEED_KMH = 12
MINIMUM_HOP_SECONDS = 30

# Trams may turn onto another line's tracks where no regular trip does: platforms of one name served by different
# lines are joined, at a cost that keeps a path on its own line's tracks when it can stay there. Platforms of the same
# lines are the two directions of one line, and joining them would let a single-ended tram reverse.
JUNCTION_RADIUS_METRES = 250
JUNCTION_PENALTY_SECONDS = 120

# Where a vehicle's trip ends at one stop and its next trip starts at another nearby, the tram gets from one to the
# other, usually round a turning loop no trip with passengers runs.
TURNING_LOOP_RADIUS_METRES = 600
TURNING_LOOP = "turning loop"

# Paths whose stop names differ are rivals when this close to the fastest one.
AMBIGUITY_SLACK_FACTOR = 1.25
AMBIGUITY_SLACK_SECONDS = 60
PATHS_TO_COMPARE = 8

# A path much slower than the run's own schedule uses tracks it does not.
PLAUSIBLE_SLOWDOWN_FACTOR = 1.5
PLAUSIBLE_SLOWDOWN_SECONDS = 300

SOURCE, TARGET = "__source__", "__target__"

type Status = Literal["override", "unique", "ambiguous", "no_path"]


class UnknownStopError(LookupError):
    """A run's end is neither a depot the app knows nor a stop of the feed."""


@dataclass(frozen=True)
class Candidate:
    stop_ids: tuple[str, ...]
    seconds: float
    lines_per_hop: tuple[str, ...]


@dataclass(frozen=True)
class Resolution:
    from_code: str
    to_code: str
    stop_ids: tuple[str, ...]
    status: Status
    candidates: tuple[Candidate, ...]


class TramNetwork:
    def __init__(
        self,
        feed: TramFeed,
        depot_stop_ids_by_code: dict[str, str],
        extra_stops: list[Stop],
        track_joins_by_gate: dict[str, tuple[str, ...]],
    ) -> None:
        """`depot_stop_ids_by_code` maps the operator's depot codes to gate stops; `extra_stops` are gates the feed
        lacks; `track_joins_by_gate` lists, for a gate, the stops its tracks lead to, where they're known."""
        self.stops: dict[str, Stop] = feed.stops | {stop.stop_id: stop for stop in extra_stops}
        self.depot_stop_ids = depot_stop_ids_by_code
        self.track_joins_by_gate = track_joins_by_gate
        self.graph = networkx.DiGraph()

        running_seconds = defaultdict(list)
        lines = defaultdict(set)
        self.lines_at_stop: dict[str, set[str]] = defaultdict(set)
        for trip_id, trip_stops in feed.trip_stops.items():
            line = feed.routes.get(feed.trips[trip_id].route_id, "")
            for stop_id in trip_stops.stop_ids:
                self.lines_at_stop[stop_id].add(line)

            hops = zip(trip_stops.stop_ids, trip_stops.stop_ids[1:], strict=False)
            for index, (from_id, to_id) in enumerate(hops):
                running_seconds[(from_id, to_id)].append(trip_stops.arrivals[index + 1] - trip_stops.departures[index])
                lines[(from_id, to_id)].add(line)

        for (from_id, to_id), seconds in running_seconds.items():
            self.graph.add_edge(
                from_id,
                to_id,
                seconds=max(MINIMUM_HOP_SECONDS, statistics.median(seconds)),
                lines=_sorted_lines(lines[(from_id, to_id)]),
            )

        self.served_stop_ids = {stop_id for stop_id in self.graph.nodes if stop_id in self.stops}
        self._join_turning_loops(feed)
        self._join_junctions(self.served_stop_ids)

        # Gates are where runs start or end, never stops they pass: the depots, and stops no tram trip serves.
        self.gate_stop_ids: set[str] = set()
        for depot_stop_id in sorted(set(self.depot_stop_ids.values())):
            self._join_gate(depot_stop_id)

    def _join_turning_loops(self, feed: TramFeed) -> None:
        trips_by_vehicle = defaultdict(list)
        for trip_id, trip in feed.trips.items():
            block = trip.block_parts
            if block is not None and trip_id in feed.trip_stops:
                timetable, line, vehicle_number, sequence = block
                trips_by_vehicle[(trip.service_id, timetable, line, vehicle_number)].append((sequence, trip_id))

        for trips in trips_by_vehicle.values():
            trips.sort()
            for (_, earlier), (_, later) in zip(trips, trips[1:], strict=False):
                end, start = feed.trip_stops[earlier].stop_ids[-1], feed.trip_stops[later].stop_ids[0]
                if end == start or self.graph.has_edge(end, start) or end not in self.stops or start not in self.stops:
                    continue

                metres = distance_metres(self.stops[end], self.stops[start])
                if metres <= TURNING_LOOP_RADIUS_METRES:
                    seconds = max(MINIMUM_HOP_SECONDS, metres / (DEPOT_TRACK_SPEED_KMH / 3.6))
                    self.graph.add_edge(end, start, seconds=seconds, lines=(TURNING_LOOP,))

    def _join_junctions(self, served: set[str]) -> None:
        by_name = defaultdict(list)
        for stop_id in sorted(served):
            by_name[self.stops[stop_id].name].append(stop_id)

        for platforms in by_name.values():
            for a in platforms:
                for b in platforms:
                    close = distance_metres(self.stops[a], self.stops[b]) <= JUNCTION_RADIUS_METRES
                    other_lines = self.lines_at_stop[a] != self.lines_at_stop[b]
                    if a != b and close and other_lines and not self.graph.has_edge(a, b):
                        self.graph.add_edge(a, b, seconds=JUNCTION_PENALTY_SECONDS, lines=("junction",))

    def _join_gate(self, gate_stop_id: str) -> None:
        if gate_stop_id not in self.stops or gate_stop_id in self.gate_stop_ids:
            return

        self.gate_stop_ids.add(gate_stop_id)
        for stop_id, metres in self.track_joins(gate_stop_id).items():
            seconds = max(MINIMUM_HOP_SECONDS, metres / (DEPOT_TRACK_SPEED_KMH / 3.6))
            for from_id, to_id in ((gate_stop_id, stop_id), (stop_id, gate_stop_id)):
                if not self.graph.has_edge(from_id, to_id):
                    self.graph.add_edge(from_id, to_id, seconds=seconds, lines=(OFF_NETWORK_TRACK,))

    def track_joins(self, gate_stop_id: str) -> dict[str, float]:
        """The stops a gate's tracks lead to, with their distance: the known ones, else the nearest few."""
        known = self.track_joins_by_gate.get(gate_stop_id, ())
        if known:
            return {stop_id: distance_metres(self.stops[gate_stop_id], self.stops[stop_id]) for stop_id in known}

        distances = {
            stop_id: distance_metres(self.stops[gate_stop_id], self.stops[stop_id])
            for stop_id in sorted(self.served_stop_ids)
            if stop_id != gate_stop_id
        }
        if not distances:
            return {}

        radius = min(DEPOT_JOIN_RADIUS_METRES, min(distances.values()) + DEPOT_JOIN_BEYOND_NEAREST_METRES)

        return {stop_id: metres for stop_id, metres in distances.items() if metres <= radius}

    def endpoints(self, code: str, name: str) -> list[str]:
        if code in self.depot_stop_ids:
            return [self.depot_stop_ids[code]]

        if code in self.served_stop_ids or code in self.gate_stop_ids:
            return [code]

        same_name = sorted(stop_id for stop_id in self.served_stop_ids if self.stops[stop_id].name == name)
        if same_name:
            return same_name

        # A stop of the feed that no tram trip serves, such as one on tracks without regular service.
        if code in self.stops:
            self._join_gate(code)
            return [code]

        return []

    def hop_seconds(self, from_id: str, to_id: str) -> float:
        """Running time of a hop: the trams' median where they run it, else estimated from the distance."""
        if self.graph.has_edge(from_id, to_id):
            return self.graph.edges[from_id, to_id]["seconds"]

        metres = distance_metres(self.stops[from_id], self.stops[to_id])

        return max(MINIMUM_HOP_SECONDS, metres / (DEPOT_TRACK_SPEED_KMH / 3.6))

    def candidate(self, stop_ids: tuple[str, ...]) -> Candidate:
        hops = list(zip(stop_ids, stop_ids[1:], strict=False))

        return Candidate(
            stop_ids=stop_ids,
            seconds=sum(self.hop_seconds(a, b) for a, b in hops),
            lines_per_hop=tuple(
                "/".join(self.graph.edges[a, b]["lines"]) if self.graph.has_edge(a, b) else "no regular service"
                for a, b in hops
            ),
        )

    def fastest_paths(self, sources: list[str], targets: list[str]) -> list[tuple[str, ...]]:
        for source in sources:
            self.graph.add_edge(SOURCE, source, seconds=0)
        for target in targets:
            self.graph.add_edge(target, TARGET, seconds=0)

        gates = self.gate_stop_ids
        endpoints = {SOURCE, TARGET, *sources, *targets}

        def seconds_unless_through_a_gate(from_id: str, to_id: str, edge: dict) -> float | None:
            """A gate is where a run starts or ends, never a stop it passes."""
            if (from_id in gates and from_id not in endpoints) or (to_id in gates and to_id not in endpoints):
                return None

            return edge["seconds"]

        try:
            paths = networkx.shortest_simple_paths(self.graph, SOURCE, TARGET, weight=seconds_unless_through_a_gate)
            return [tuple(path[1:-1]) for path in islice(paths, PATHS_TO_COMPARE)]
        except networkx.NetworkXNoPath:
            return []
        finally:
            self.graph.remove_node(SOURCE)
            self.graph.remove_node(TARGET)


class PathFinder:
    def __init__(self, network: TramNetwork, overrides: dict[tuple[str, str], tuple[str, ...]]) -> None:
        self.network = network
        self.overrides = overrides
        self._resolved: dict[tuple[str, str, str, str, int], Resolution] = {}

    def resolve(self, from_code: str, from_name: str, to_code: str, to_name: str, scheduled_seconds: int) -> Resolution:
        key = (from_code, from_name, to_code, to_name, scheduled_seconds)
        if key not in self._resolved:
            self._resolved[key] = self._resolve(from_code, from_name, to_code, to_name, scheduled_seconds)

        return self._resolved[key]

    def _resolve(
        self, from_code: str, from_name: str, to_code: str, to_name: str, scheduled_seconds: int
    ) -> Resolution:
        if (from_code, to_code) in self.overrides:
            stop_ids = self.overrides[(from_code, to_code)]

            return Resolution(from_code, to_code, stop_ids, "override", (self.network.candidate(stop_ids),))

        sources = self.network.endpoints(from_code, from_name)
        targets = self.network.endpoints(to_code, to_name)
        candidates = self._distinct_candidates(sources, targets)

        plausible_limit = scheduled_seconds * PLAUSIBLE_SLOWDOWN_FACTOR + PLAUSIBLE_SLOWDOWN_SECONDS
        plausible = [candidate for candidate in candidates if candidate.seconds <= plausible_limit]
        if plausible:
            fastest = plausible[0]
            rivals = [
                candidate
                for candidate in plausible[1:]
                if candidate.seconds <= fastest.seconds * AMBIGUITY_SLACK_FACTOR + AMBIGUITY_SLACK_SECONDS
                and not self._same_route(candidate, fastest)
            ]
            if not rivals:
                return Resolution(from_code, to_code, plausible[0].stop_ids, "unique", tuple(candidates))

            status: Status = "ambiguous"
        else:
            status = "no_path"

        endpoints = (
            candidates[0].stop_ids[0] if candidates else self._any_stop(from_code, from_name, sources),
            candidates[0].stop_ids[-1] if candidates else self._any_stop(to_code, to_name, targets),
        )
        logger.warning(
            "%s path from %s %s to %s %s: using its endpoints only; add it to the paths file",
            status.replace("_", " ").capitalize(),
            from_code,
            from_name,
            to_code,
            to_name,
        )

        return Resolution(from_code, to_code, endpoints, status, tuple(candidates))

    def _any_stop(self, code: str, name: str, tram_stops: list[str]) -> str:
        """A stop to end a run at when no tram path reaches it: a tram platform, else any stop of the name."""
        if tram_stops:
            return tram_stops[0]

        if code in self.network.stops:
            return code

        same_name = [stop.stop_id for stop in self.network.stops.values() if stop.name == name]
        if same_name:
            return same_name[0]

        raise UnknownStopError(f"No stop for {code} {name}")

    def _distinct_candidates(self, sources: list[str], targets: list[str]) -> list[Candidate]:
        """The fastest paths, one per sequence of stop names, so platforms alone do not make two paths rivals."""
        if not sources or not targets:
            return []

        distinct: dict[tuple[str, ...], Candidate] = {}
        for stop_ids in self.network.fastest_paths(sources, targets):
            names = self._names(stop_ids)
            if names not in distinct:
                distinct[names] = self.network.candidate(stop_ids)

        return sorted(distinct.values(), key=lambda candidate: candidate.seconds)

    def _names(self, stop_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Stop names in order, with a name repeated by consecutive platforms written once."""
        names = []
        for stop_id in stop_ids:
            name = self.network.stops[stop_id].name
            if not names or names[-1] != name:
                names.append(name)

        return tuple(names)

    def _same_route(self, a: Candidate, b: Candidate) -> bool:
        """Whether one path only skips or adds stops along the other, as depot tracks joining nearby stops do."""
        a_names, b_names = self._names(a.stop_ids), self._names(b.stop_ids)
        shorter, longer = sorted((a_names, b_names), key=len)
        remaining = iter(longer)

        return all(name in remaining for name in shorter)


def load_overrides(path: Path) -> dict[tuple[str, str], tuple[str, ...]]:
    if not path.exists():
        return {}

    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or []

    return {
        (str(entry["from"]), str(entry["to"])): tuple(str(stop_id) for stop_id in entry["stops"]) for entry in entries
    }


def distance_metres(a: Stop, b: Stop) -> float:
    mean_latitude = math.radians((a.lat + b.lat) / 2)
    north = math.radians(b.lat - a.lat) * 6_371_000
    east = math.radians(b.lon - a.lon) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)


def _sorted_lines(lines: set[str]) -> tuple[str, ...]:
    return tuple(sorted(lines, key=lambda line: (len(line), line)))
