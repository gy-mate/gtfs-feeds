"""The passenger runs whose way the build couldn't settle, and the mail that asks for a decision about them: what is
open, and a text to paste to Claude Code, which finds proof in the captured realtime data or says when to capture."""

import dataclasses
import datetime
import hashlib
import itertools
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from depot_trips_gtfs.bkv.schedule import ChainOnService, RunTrip
from depot_trips_gtfs.bkv.sheet import SheetRow
from depot_trips_gtfs.gtfs import Stop
from depot_trips_gtfs.paths import PathFinder, Resolution

logger = logging.getLogger(__name__)

LOCAL_TIMEZONE = ZoneInfo("Europe/Budapest")

type Problem = Literal["ambiguous", "no_path", "unknown_stop", "straight_line"]

PROBLEMS: dict[Problem, str] = {
    "ambiguous": "several routes are possible",
    "no_path": "no route was found",
    "unknown_stop": "an end isn't a stop of BKK's feed",
    "straight_line": "OSM's tracks don't connect these two stops, so the shape has a straight line between them",
}
ACTIVITIES = {"GF": "pull-out", "FG": "pull-in"}
MOST_CANDIDATES = 8
MOST_RUNS_LISTED = 5
# A tram may run early or late: capture this long before and after its run.
CAPTURE_MARGIN = datetime.timedelta(minutes=15)

INSTRUCTIONS = """\
hu_bkk/depot-trips-GTFS: the build couldn't settle the paths below. For each of them:
1. First check the captured realtime data for proof: trams that ran between these two ends, on any day.
2. If there is proof, show me what the trams did, and which path it supports.
3. If there isn't any, recommend a time slot in which I should capture. The next runs are listed below.
4. Then put the path on an Artifact with a map, with the proof or the lack of it, and let me decide there. Add my pick
   to paths.yaml or shape_hops.yaml, and raise BUILD_VERSION."""


@dataclass(frozen=True)
class OpenCandidate:
    """A route the run may take."""

    seconds: int
    metres: int
    # Each stop's ID and name, in order.
    stops: tuple[tuple[str, str], ...]
    # Whether it is as long as the run's route on the sheet; None where the sheet doesn't say.
    fits: bool | None = None


@dataclass(frozen=True)
class OpenPath:
    """A way that isn't settled, and one day's run that takes it: between the run's ends, or, for a straight line,
    between two neighbouring stops of it."""

    problem: Problem
    from_code: str
    from_name: str
    to_code: str
    to_name: str
    # The run: its line, times in seconds past midnight, and route on the sheet.
    line: str
    vehicle_number: str
    activity: str
    start_seconds: int
    end_seconds: int
    route_metres: int | None
    routing_code: str | None
    published: bool
    candidates: tuple[OpenCandidate, ...] = ()

    @property
    def key(self) -> tuple[str, str, str, int]:
        """What one decision settles: a straight line is the same whatever the run's length."""
        return self.problem, self.from_code, self.to_code, self.route_metres or 0

    def to_json(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_json(cls, stored: dict) -> OpenPath:
        candidates = tuple(
            OpenCandidate(
                candidate["seconds"],
                candidate["metres"],
                tuple((stop_id, name) for stop_id, name in candidate["stops"]),
                candidate["fits"],
            )
            for candidate in stored["candidates"]
        )

        return dataclasses.replace(cls(**stored), candidates=candidates)


def open_paths(
    chains: Iterable[ChainOnService],
    straight_hops: Collection[tuple[str, str]],
    finder: PathFinder,
    routes: Mapping[str, str],
) -> list[OpenPath]:
    """What isn't settled about a day's passenger runs: their paths, and the hops their shapes run straight along."""
    stops = finder.network.stops
    found = []
    for chain in chains:
        trips = {id(trip.row): trip for trip in chain.trips}
        for row, resolution in chain.unsettled:
            trip = trips.get(id(row))
            found.append(
                _open_path(
                    _problem(resolution),
                    (row.from_code, row.from_name),
                    (row.to_code, row.to_name),
                    row,
                    trip,
                    routes,
                    _open_candidates(resolution, row.route_metres, finder) if resolution is not None else (),
                )
            )

        for trip in chain.trips:
            if not trip.published:
                continue

            for from_id, to_id in itertools.pairwise(trip.stop_ids[trip.published_part]):
                if (from_id, to_id) in straight_hops:
                    ends = (from_id, stops[from_id].name), (to_id, stops[to_id].name)
                    path = _open_path("straight_line", *ends, trip.row, trip, routes, ())
                    found.append(dataclasses.replace(path, route_metres=None, routing_code=None))

    return found


def _problem(resolution: Resolution | None) -> Problem:
    if resolution is None:
        return "unknown_stop"

    return "no_path" if resolution.status == "no_path" else "ambiguous"


def _open_path(
    problem: Problem,
    start: tuple[str, str],
    end: tuple[str, str],
    row: SheetRow,
    trip: RunTrip | None,
    routes: Mapping[str, str],
    candidates: tuple[OpenCandidate, ...],
) -> OpenPath:
    route_id = trip.published_route_id if trip is not None else row.published_route_id

    return OpenPath(
        problem,
        *start,
        *end,
        line=routes.get(route_id, route_id),
        vehicle_number=row.vehicle_number,
        activity=row.activity,
        start_seconds=row.start_seconds,
        end_seconds=row.end_seconds,
        route_metres=row.route_metres,
        routing_code=row.routing_code,
        published=trip is not None and trip.published,
        candidates=candidates,
    )


def _open_candidates(resolution: Resolution, route_metres: int | None, finder: PathFinder) -> tuple[OpenCandidate, ...]:
    stops: Mapping[str, Stop] = finder.network.stops
    fastest = sorted(resolution.candidates, key=lambda candidate: candidate.seconds)

    return tuple(
        OpenCandidate(
            round(candidate.seconds),
            round(finder.expected_metres(candidate)),
            tuple((stop_id, stops[stop_id].name) for stop_id in candidate.stop_ids),
            finder.fits(candidate, route_metres) if route_metres is not None else None,
        )
        for candidate in fastest[:MOST_CANDIDATES]
    )


def report_open_paths(runs: Sequence[tuple[datetime.date, OpenPath]], now: datetime.datetime) -> None:
    """Log the days' open paths as one error, whose kind is the list of paths: one mail as long as the list stays the
    same, however many builds run meanwhile."""
    runs_by_key: dict[tuple, list[tuple[datetime.date, OpenPath]]] = defaultdict(list)
    for day, path in runs:
        runs_by_key[path.key].append((day, path))

    if not runs_by_key:
        return

    listed = [
        sorted(of_path, key=lambda run: (run[0], run[1].start_seconds)) for _, of_path in sorted(runs_by_key.items())
    ]
    digest = hashlib.sha256(repr(sorted(runs_by_key)).encode()).hexdigest()[:16]
    paths = "1 tram path needs" if len(listed) == 1 else f"{len(listed)} tram paths need"
    logger.error(
        "%s",
        _summary(listed),
        extra={
            "error_kind": f"build | open paths {digest}",
            "mail_subject": f"{paths} your decision",
            "mail_details": "\n\n".join(
                ["---", INSTRUCTIONS, *(_described(number, runs, now) for number, runs in enumerate(listed, start=1))]
            ),
        },
    )


def _summary(listed: list[list[tuple[datetime.date, OpenPath]]]) -> str:
    """What is open and what that means for the feed, in one paragraph."""
    unsettled = [path for runs in listed for _, path in runs if path.problem != "straight_line"]
    left_out = sum(not path.published for path in unsettled)
    straight = [runs for runs in listed if runs[0][1].problem == "straight_line"]

    sentences = []
    if left_out:
        they_are = "it isn't" if left_out == 1 else "they aren't"
        sentences.append(
            f"The build couldn't settle the path of {_counted(left_out, 'depot run')}, so {they_are} published."
        )
    if len(unsettled) > left_out:
        published = len(unsettled) - left_out
        sentences.append(
            f"{_counted(published, 'depot run')} whose path isn't settled "
            f"{'is' if published == 1 else 'are'} published without the stops between the ends."
        )
    if straight:
        sentences.append(
            f"OSM's tracks don't connect {_counted(len(straight), 'pair')} of stops, so the shapes of "
            f"{_counted(sum(map(len, straight)), 'published depot run')} have a straight line there."
        )
    sentences.append("To decide, paste everything below the line to Claude Code in the gtfs-feeds repository.")

    return " ".join(sentences)


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _described(number: int, runs: list[tuple[datetime.date, OpenPath]], now: datetime.datetime) -> str:
    """One path for the text to paste: its ends, the runs that take it, when to capture it, and the routes to choose
    from."""
    _, path = runs[0]
    lines = [
        f"PATH {number}: {path.from_code} {path.from_name} → {path.to_code} {path.to_name}: {PROBLEMS[path.problem]}"
    ]
    if path.route_metres is not None:
        code = f", {path.routing_code} (Útv. vez.)" if path.routing_code else ""
        lines.append(f"  Sheet: {path.route_metres:,} m (Útv. hossz){code}")

    lines.append("  Runs:")
    for day, run in runs[:MOST_RUNS_LISTED]:
        activity = ACTIVITIES.get(run.activity, run.activity)
        published = "published" if run.published else "not published"
        lines.append(
            f"  - {_period(*_times(day, run))}, line {run.line}, vehicle {run.vehicle_number}, {activity}, {published}"
        )
    if len(runs) > MOST_RUNS_LISTED:
        lines.append(f"  - and {len(runs) - MOST_RUNS_LISTED} more, the last on {_day(runs[-1][0])}")

    coming = [times for times in (_times(day, run) for day, run in runs) if times[0] > now]
    if coming:
        start, end = min(coming)
        lines.append(f"  Capture slot for the next run: {_period(start - CAPTURE_MARGIN, end + CAPTURE_MARGIN)}")

    if path.candidates and all(candidate.fits is False for candidate in path.candidates):
        lines.append("  None of these routes is as long as the sheet's, so the run probably takes another one:")
    for letter, candidate in zip("ABCDEFGH", path.candidates, strict=False):
        length = f"{candidate.metres:,} m{' (as the sheet)' if candidate.fits else ''}"
        stops = ", ".join(f"{stop_id} {name}" for stop_id, name in candidate.stops)
        lines.append(f"  {letter}: {round(candidate.seconds / 60)} min, {length}: {stops}")

    return "\n".join(lines)


def _times(day: datetime.date, run: OpenPath) -> tuple[datetime.datetime, datetime.datetime]:
    """When a service day's run starts and ends: after midnight, that is on the next day."""
    midnight = datetime.datetime.combine(day, datetime.time())
    start, end = (
        (midnight + datetime.timedelta(seconds=seconds)).replace(tzinfo=LOCAL_TIMEZONE)
        for seconds in (run.start_seconds, run.end_seconds)
    )

    return start, end


def _period(start: datetime.datetime, end: datetime.datetime) -> str:
    until = f"{end:%H:%M}" if end.date() == start.date() else f"{_day(end)}, {end:%H:%M}"

    return f"{_day(start)}, {start:%H:%M} – {until}"


def _day(day: datetime.date) -> str:
    return f"{day:%a} {day.day} {day:%b %Y}"
