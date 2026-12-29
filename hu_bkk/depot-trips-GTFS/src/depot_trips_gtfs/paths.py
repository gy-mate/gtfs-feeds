"""Finds the stops a depot run passes, over the tracks the feed's own tram trips use."""

import logging
import math
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import astuple, dataclass, replace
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

# A path fits a run whose sheet gives its route's length when the path, with the track inside the depots at its ends,
# is this close to it. Where none of the fastest paths fits, this many are searched.
LENGTH_TOLERANCE_SHARE = 0.10
LENGTH_TOLERANCE_METRES = 150
PATHS_TO_COMPARE_BY_LENGTH = 30
# The track inside a depot's grounds, learned from the runs to or from it whose path is settled.
MOST_DEPOT_ALLOWANCE_METRES = 1200

SOURCE, TARGET = "__source__", "__target__"

type Status = Literal["override", "unique", "ambiguous", "no_path", "length_mismatch"]


class UnknownStopError(LookupError):
    """A run's end is neither a depot the app knows nor a stop of the feed."""


@dataclass(frozen=True)
class Candidate:
    stop_ids: tuple[str, ...]
    seconds: float
    lines_per_hop: tuple[str, ...]
    metres: float = 0.0


@dataclass(frozen=True)
class Override:
    """A path the paths file settles for a pair; `length` (the sheet's Útv. hossz) picks it among the pair's others."""

    stop_ids: tuple[str, ...]
    length: int | None = None


@dataclass(frozen=True)
class Resolution:
    from_code: str
    to_code: str
    stop_ids: tuple[str, ...]
    status: Status
    candidates: tuple[Candidate, ...]
    # The run's route length on the sheet, the path's with the depots' inner track, and whether they disagree.
    sheet_metres: int | None = None
    expected_metres: float | None = None
    length_off: bool = False


class TramNetwork:
    def __init__(
        self,
        feed: TramFeed,
        depot_stop_ids_by_code: dict[str, str],
        extra_stops: list[Stop],
        track_joins_by_gate: dict[str, tuple[str, ...]],
        skipped_stop_ids: frozenset[str] = frozenset(),
        depot_departure_stop_ids_by_code: dict[str, str] | None = None,
    ) -> None:
        """`depot_stop_ids_by_code` maps the operator's depot codes to gate stops; `extra_stops` are gates the feed
        lacks; `track_joins_by_gate` lists, for a gate, the stops its tracks lead to, where they're known.
        `skipped_stop_ids` are stops the feed's trips call at that don't exist: the hops around them become one.
        `depot_departure_stop_ids_by_code` are the gates runs leaving a depot start at, where they differ from the one
        runs arriving end at."""
        self.stops: dict[str, Stop] = feed.stops | {stop.stop_id: stop for stop in extra_stops}
        self.depot_stop_ids = depot_stop_ids_by_code
        self.depot_departure_stop_ids = depot_departure_stop_ids_by_code or {}
        self.track_joins_by_gate = track_joins_by_gate
        self.graph = networkx.DiGraph()

        running_seconds = defaultdict(list)
        running_metres = defaultdict(list)
        lines = defaultdict(set)
        self.lines_at_stop: dict[str, set[str]] = defaultdict(set)
        for trip_id, trip_stops in feed.trip_stops.items():
            line = feed.routes.get(feed.trips[trip_id].route_id, "")
            kept = [index for index, stop_id in enumerate(trip_stops.stop_ids) if stop_id not in skipped_stop_ids]
            for index in kept:
                self.lines_at_stop[trip_stops.stop_ids[index]].add(line)

            for index, next_index in zip(kept, kept[1:], strict=False):
                from_id, to_id = trip_stops.stop_ids[index], trip_stops.stop_ids[next_index]
                running_seconds[(from_id, to_id)].append(trip_stops.arrivals[next_index] - trip_stops.departures[index])
                metres = trip_stops.distances[next_index] - trip_stops.distances[index]
                if math.isfinite(metres) and metres > 0:
                    running_metres[(from_id, to_id)].append(metres)
                lines[(from_id, to_id)].add(line)

        for (from_id, to_id), seconds in running_seconds.items():
            along_shapes = running_metres.get((from_id, to_id))
            self.graph.add_edge(
                from_id,
                to_id,
                seconds=max(MINIMUM_HOP_SECONDS, statistics.median(seconds)),
                metres=statistics.median(along_shapes) if along_shapes else self._straight_metres(from_id, to_id),
                lines=_sorted_lines(lines[(from_id, to_id)]),
            )

        self.served_stop_ids = {stop_id for stop_id in self.graph.nodes if stop_id in self.stops}
        self._join_turning_loops(feed)
        self._join_junctions(self.served_stop_ids)

        # Gates are where runs start or end, never stops they pass: the depots, and stops no tram trip serves.
        self.gate_stop_ids: set[str] = set()
        for depot_stop_id in sorted({*self.depot_stop_ids.values(), *self.depot_departure_stop_ids.values()}):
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
                    self.graph.add_edge(end, start, seconds=seconds, metres=metres, lines=(TURNING_LOOP,))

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
                        self.graph.add_edge(
                            a,
                            b,
                            seconds=JUNCTION_PENALTY_SECONDS,
                            metres=self._straight_metres(a, b),
                            lines=("junction",),
                        )

    def _join_gate(self, gate_stop_id: str) -> None:
        if gate_stop_id not in self.stops or gate_stop_id in self.gate_stop_ids:
            return

        self.gate_stop_ids.add(gate_stop_id)
        for stop_id, metres in self.track_joins(gate_stop_id).items():
            seconds = max(MINIMUM_HOP_SECONDS, metres / (DEPOT_TRACK_SPEED_KMH / 3.6))
            for from_id, to_id in ((gate_stop_id, stop_id), (stop_id, gate_stop_id)):
                if not self.graph.has_edge(from_id, to_id):
                    self.graph.add_edge(from_id, to_id, seconds=seconds, metres=metres, lines=(OFF_NETWORK_TRACK,))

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

    def endpoints(self, code: str, name: str, departing: bool = False) -> list[str]:
        """The stops a run may start (`departing`) or end at for the sheet's code and name."""
        if departing and code in self.depot_departure_stop_ids:
            return [self.depot_departure_stop_ids[code]]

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

    def hop_metres(self, from_id: str, to_id: str) -> float:
        """Length of a hop: along the trams' shapes where they run it, else as the crow flies."""
        if self.graph.has_edge(from_id, to_id):
            return self.graph.edges[from_id, to_id]["metres"]

        return self._straight_metres(from_id, to_id)

    def candidate(self, stop_ids: tuple[str, ...]) -> Candidate:
        hops = list(zip(stop_ids, stop_ids[1:], strict=False))

        return Candidate(
            stop_ids=stop_ids,
            seconds=sum(self.hop_seconds(a, b) for a, b in hops),
            lines_per_hop=tuple(
                "/".join(self.graph.edges[a, b]["lines"]) if self.graph.has_edge(a, b) else "no regular service"
                for a, b in hops
            ),
            metres=sum(self.hop_metres(a, b) for a, b in hops),
        )

    def _straight_metres(self, from_id: str, to_id: str) -> float:
        if from_id not in self.stops or to_id not in self.stops:
            return 0.0

        return distance_metres(self.stops[from_id], self.stops[to_id])

    def fastest_paths(
        self, sources: list[str], targets: list[str], count: int = PATHS_TO_COMPARE
    ) -> list[tuple[str, ...]]:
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
            return [tuple(path[1:-1]) for path in islice(paths, count)]
        except networkx.NetworkXNoPath:
            return []
        finally:
            self.graph.remove_node(SOURCE)
            self.graph.remove_node(TARGET)


@dataclass(frozen=True)
class RunEnds:
    """What resolving a run's path takes: its ends as the sheet names them, its scheduled time and route length."""

    from_code: str
    from_name: str
    to_code: str
    to_name: str
    scheduled_seconds: int
    sheet_metres: int | None = None


class PathFinder:
    def __init__(self, network: TramNetwork, overrides: dict[tuple[str, str], tuple[Override, ...]]) -> None:
        self.network = network
        self.overrides = _with_known_stops(overrides, network)
        # The track inside each depot's grounds, by its gate stop; see learn_depot_allowances.
        self.depot_allowances: dict[str, float] = {}
        self._resolved: dict[RunEnds, Resolution] = {}

    def resolve(
        self,
        from_code: str,
        from_name: str,
        to_code: str,
        to_name: str,
        scheduled_seconds: int,
        sheet_metres: int | None = None,
    ) -> Resolution:
        """The stops a run passes. With the sheet's route length, the path must fit it; without, the fastest wins."""
        run = RunEnds(from_code, from_name, to_code, to_name, scheduled_seconds, sheet_metres)
        if run not in self._resolved:
            self._resolved[run] = self._resolve(run)

        return self._resolved[run]

    def learn_depot_allowances(self, runs: Iterable[RunEnds]) -> dict[str, float]:
        """Per depot, how much longer the sheet's routes are than the paths to its gate: the median over the runs with
        one end at that depot whose path the network settles by time alone."""
        differences = defaultdict(list)
        for run in runs:
            if run.sheet_metres is None or (run.from_code in self.network.depot_stop_ids) == (
                run.to_code in self.network.depot_stop_ids
            ):
                continue

            try:
                resolution = self.resolve(*astuple(run)[:5])
            except UnknownStopError:
                continue

            # Only paths that reach the depot's gate: one the paths file ends at the last stop before it says nothing of
            # the track inside.
            gate = resolution.stop_ids[0] if run.from_code in self.network.depot_stop_ids else resolution.stop_ids[-1]
            if resolution.status in ("unique", "override") and gate in self.network.gate_stop_ids:
                differences[gate].append(run.sheet_metres - self.network.candidate(resolution.stop_ids).metres)

        self.depot_allowances = {
            gate: min(max(statistics.median(values), 0.0), MOST_DEPOT_ALLOWANCE_METRES)
            for gate, values in differences.items()
        }
        self._resolved.clear()

        return self.depot_allowances

    def expected_metres(self, candidate: Candidate) -> float:
        """The candidate's length with the track inside the depots at its ends, to compare with a sheet's."""
        ends = {candidate.stop_ids[0], candidate.stop_ids[-1]} if candidate.stop_ids else set()

        return candidate.metres + sum(self.depot_allowances.get(stop_id, 0.0) for stop_id in ends)

    def fits(self, candidate: Candidate, sheet_metres: int) -> bool:
        return abs(sheet_metres - self.expected_metres(candidate)) <= self._tolerance(sheet_metres)

    @staticmethod
    def _tolerance(sheet_metres: int) -> float:
        return max(LENGTH_TOLERANCE_SHARE * sheet_metres, LENGTH_TOLERANCE_METRES)

    def _resolve(self, run: RunEnds) -> Resolution:
        if (run.from_code, run.to_code) in self.overrides:
            return self._overridden(run)

        sources = self.network.endpoints(run.from_code, run.from_name, departing=True)
        targets = self.network.endpoints(run.to_code, run.to_name)
        candidates = self._distinct_candidates(sources, targets)
        plausible = self._plausible(candidates, run.scheduled_seconds)

        if run.sheet_metres is not None:
            by_length = self._by_length(run, sources, targets, candidates, plausible)
            if by_length is not None:
                return by_length

        if plausible:
            fastest = plausible[0]
            rivals = [
                candidate
                for candidate in plausible[1:]
                if candidate.seconds <= fastest.seconds * AMBIGUITY_SLACK_FACTOR + AMBIGUITY_SLACK_SECONDS
                and not self._same_route(candidate, fastest)
            ]
            if not rivals:
                if run.sheet_metres is None:
                    return Resolution(run.from_code, run.to_code, fastest.stop_ids, "unique", tuple(candidates))

                # No path fits the sheet's length: keep the fastest, as without it, and say so.
                logger.warning(
                    "No path from %s %s to %s %s fits its %d m route; using the fastest, %.0f m long",
                    run.from_code,
                    run.from_name,
                    run.to_code,
                    run.to_name,
                    run.sheet_metres,
                    self.expected_metres(fastest),
                )

                return Resolution(
                    run.from_code,
                    run.to_code,
                    fastest.stop_ids,
                    "length_mismatch",
                    tuple(candidates),
                    run.sheet_metres,
                    self.expected_metres(fastest),
                    length_off=True,
                )

            status: Status = "ambiguous"
        else:
            status = "no_path"

        return self._endpoints_only(run, status, candidates, sources, targets)

    def _overridden(self, run: RunEnds) -> Resolution:
        """The paths file's path for the pair: of several, the one whose length is closest to the run's route."""
        overrides = self.overrides[(run.from_code, run.to_code)]
        if run.sheet_metres is not None and len(overrides) > 1:
            sheet_metres = run.sheet_metres
            override = min(
                overrides,
                key=lambda o: abs(o.length - sheet_metres) if o.length is not None else math.inf,
            )
        else:
            override = next((o for o in overrides if o.length is None), overrides[0])

        candidate = self.network.candidate(override.stop_ids)
        # A path settled for its route's length fits that length, even where it can't show all of it, e.g. one that
        # starts at the first stop after a depot exit no gate stands for.
        confirmed = (
            run.sheet_metres is not None
            and override.length is not None
            and abs(run.sheet_metres - override.length) <= self._tolerance(run.sheet_metres)
        )
        length_off = run.sheet_metres is not None and not confirmed and not self.fits(candidate, run.sheet_metres)

        return Resolution(
            run.from_code,
            run.to_code,
            override.stop_ids,
            "override",
            (candidate,),
            run.sheet_metres,
            self.expected_metres(candidate),
            length_off,
        )

    def _by_length(
        self,
        run: RunEnds,
        sources: list[str],
        targets: list[str],
        candidates: list[Candidate],
        plausible: list[Candidate],
    ) -> Resolution | None:
        """The one route among the plausible paths that fits the sheet's length, searching further when the fastest
        don't; an ambiguous resolution when routes that differ both fit; None when none does."""
        assert run.sheet_metres is not None
        sheet_metres = run.sheet_metres
        fitting = [candidate for candidate in plausible if self.fits(candidate, sheet_metres)]
        if not fitting:
            candidates = self._distinct_candidates(sources, targets, PATHS_TO_COMPARE_BY_LENGTH)
            plausible = self._plausible(candidates, run.scheduled_seconds)
            fitting = [candidate for candidate in plausible if self.fits(candidate, sheet_metres)]
            if not fitting:
                return None

        best = min(fitting, key=lambda candidate: abs(sheet_metres - self.expected_metres(candidate)))
        if any(not self._same_route(candidate, best) for candidate in fitting):
            return self._endpoints_only(run, "ambiguous", candidates, sources, targets)

        return Resolution(
            run.from_code,
            run.to_code,
            best.stop_ids,
            "unique",
            tuple(candidates),
            sheet_metres,
            self.expected_metres(best),
        )

    def _plausible(self, candidates: list[Candidate], scheduled_seconds: int) -> list[Candidate]:
        plausible_limit = scheduled_seconds * PLAUSIBLE_SLOWDOWN_FACTOR + PLAUSIBLE_SLOWDOWN_SECONDS

        return [candidate for candidate in candidates if candidate.seconds <= plausible_limit]

    def _endpoints_only(
        self, run: RunEnds, status: Status, candidates: list[Candidate], sources: list[str], targets: list[str]
    ) -> Resolution:
        endpoints = (
            candidates[0].stop_ids[0] if candidates else self._any_stop(run.from_code, run.from_name, sources),
            candidates[0].stop_ids[-1] if candidates else self._any_stop(run.to_code, run.to_name, targets),
        )
        logger.warning(
            "%s path from %s %s to %s %s: using its endpoints only; add it to the paths file",
            status.replace("_", " ").capitalize(),
            run.from_code,
            run.from_name,
            run.to_code,
            run.to_name,
        )

        return Resolution(run.from_code, run.to_code, endpoints, status, tuple(candidates), run.sheet_metres)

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

    def _distinct_candidates(
        self, sources: list[str], targets: list[str], count: int = PATHS_TO_COMPARE
    ) -> list[Candidate]:
        """The fastest paths, one per sequence of stop names, so platforms alone do not make two paths rivals."""
        if not sources or not targets:
            return []

        distinct: dict[tuple[str, ...], Candidate] = {}
        for stop_ids in self.network.fastest_paths(sources, targets, count):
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


def load_overrides(path: Path) -> dict[tuple[str, str], tuple[Override, ...]]:
    """The paths file's paths by (from, to) code: one per pair, or one per route length where a pair has several."""
    if not path.exists():
        return {}

    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    overrides: dict[tuple[str, str], list[Override]] = defaultdict(list)
    for entry in entries:
        length = entry.get("length")
        overrides[(str(entry["from"]), str(entry["to"]))].append(
            Override(tuple(str(stop_id) for stop_id in entry["stops"]), int(length) if length is not None else None)
        )

    return {pair: tuple(paths) for pair, paths in overrides.items()}


def _with_known_stops(
    overrides: dict[tuple[str, str], tuple[Override, ...]], network: TramNetwork
) -> dict[tuple[str, str], tuple[Override, ...]]:
    """The paths file's paths without the stops the feed doesn't have now: BKK's leaves some out for part of the year.
    The runs pass them without stopping. A path left with fewer than two stops is no path."""
    known = {}
    for (from_code, to_code), paths in overrides.items():
        kept = []
        for path in paths:
            stop_ids = tuple(stop_id for stop_id in path.stop_ids if stop_id in network.stops)
            if len(stop_ids) < len(path.stop_ids):
                logger.warning(
                    "The paths file's path from %s to %s passes stops the feed doesn't have now; skipping them: %s",
                    from_code,
                    to_code,
                    ", ".join(stop_id for stop_id in path.stop_ids if stop_id not in network.stops),
                )
            if len(stop_ids) >= 2 or stop_ids == path.stop_ids:
                kept.append(replace(path, stop_ids=stop_ids))

        if kept:
            known[(from_code, to_code)] = tuple(kept)

    return known


def distance_metres(a: Stop, b: Stop) -> float:
    mean_latitude = math.radians((a.lat + b.lat) / 2)
    north = math.radians(b.lat - a.lat) * 6_371_000
    east = math.radians(b.lon - a.lon) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)


def _sorted_lines(lines: set[str]) -> tuple[str, ...]:
    return tuple(sorted(lines, key=lambda line: (len(line), line)))
