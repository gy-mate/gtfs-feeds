"""Checks the depot runs' paths against how trams were seen to run: recorded VehiclePositions snapshots, the GTFS
feed valid while they were recorded, and the Alerts that explain detours."""

import datetime
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from depot_trips_gtfs.bkv.build import BUDAPEST_OSM_RELATION
from depot_trips_gtfs.bkv.depots import DEPOT_CODE_PREFIX, DEPOTS, resolve_depot_stops
from depot_trips_gtfs.bkv.path_overrides import PATHS_FILE
from depot_trips_gtfs.bkv.sheet import Activity, Chain, read_sheet
from depot_trips_gtfs.gtfs import GtfsArchive, TramFeed
from depot_trips_gtfs.observed import (
    TRACK_EFFECTS,
    Area,
    Fit,
    LatLon,
    Leg,
    ObservedAlert,
    Stay,
    Timeline,
    fetch_osm_areas,
    find_stays,
    fit,
    legs_around_stays,
    path_along_track,
    read_alerts,
    read_vehicle_positions,
    split_at_gaps,
    stops_near_track,
)
from depot_trips_gtfs.paths import PathFinder, TramNetwork, UnknownStopError, load_overrides
from depot_trips_gtfs.shapes import ShapeBuilder, metres_between

logger = logging.getLogger(__name__)

TIMEZONE = ZoneInfo("Europe/Budapest")

# A stay this close to a depot's grounds is in the depot ...
DEPOT_BUFFER_METRES = 30
# ... and a vehicle this close to them hasn't left the depot.
DEPOT_SURROUNDINGS_METRES = 150
# A run seen this long on another depot's grounds called there on the way, rather than passing its gate.
CALL_AT_DEPOT_SECONDS = 3 * 60
# Longer than this between a trip and the depot, the vehicle did something else on the way.
LEG_MAX_SECONDS = 2 * 3600
# A stay elsewhere this long is worth listing: a tram stabled away from the depots.
STABLED_SECONDS = 60 * 60

# A vehicle missing from the feed for longer than this ran unseen in between, and a run seen along less than this
# outside the depot shows too little of its path to check.
UNSEEN_GAP_SECONDS = 120
SEEN_RUN_METRES = 500

# The stops a vehicle passed lie this close to its track.
CORRIDOR_METRES = 40
ALERT_STOP_METRES = 30

TRACK_POINTS_IN_REPORT = 150
SHAPE_POINT_SPACING_METRES = 15
SHAPE_ID_PREFIX = "VERIFY_"


@dataclass(frozen=True, order=True)
class PairKey:
    """Runs between one terminus and one depot, in one direction, whatever their line."""

    activity: Activity
    terminus: str
    depot_code: str

    @property
    def text(self) -> str:
        return f"{self.activity}|{self.terminus}|{self.depot_code}"


@dataclass
class PlannedPath:
    stop_ids: tuple[str, ...]
    statuses: set[str] = field(default_factory=set)
    route_ids: set[str] = field(default_factory=set)
    vehicle_numbers: set[str] = field(default_factory=set)
    row_kinds: set[str] = field(default_factory=set)


@dataclass
class ObservedRun:
    vehicle_id: str
    leg: Leg
    key: PairKey
    route_id: str
    start: int
    end: int
    pieces: list[list[LatLon]]
    candidates: list[tuple[str, ...]]


def verify_paths(gtfs_path: Path, sheet_path: Path, observed_gtfs_path: Path, snapshot_dir: Path, out: Path) -> None:
    sheet = read_sheet(sheet_path)
    archive = GtfsArchive(gtfs_path)
    feed = archive.load_tram_feed()
    with httpx.Client(timeout=30) as client:
        depot_stops = resolve_depot_stops(set(feed.stops), client)

    network = TramNetwork(feed, depot_stops.stop_ids_by_code, depot_stops.new_stops, depot_stops.track_joins_by_stop_id)
    finder = PathFinder(network, load_overrides(PATHS_FILE))
    planned = _planned_paths(sheet.chains_with_passengers, network, finder)
    logger.info("%d pairs of terminus and depot in the sheet", len(planned))

    observed_feed = GtfsArchive(observed_gtfs_path).load_tram_feed()
    tram_route_ids = {trip.route_id for trip in observed_feed.trips.values()}
    timelines = read_vehicle_positions(snapshot_dir, keep_route=tram_route_ids.__contains__)
    alerts = read_alerts(snapshot_dir)
    logger.info("%d tram vehicles and %d alerts in the snapshots", len(timelines), len(alerts))

    areas_by_osm_id = fetch_osm_areas(depot.osm_area for depot in DEPOTS.values() if depot.osm_area)
    areas = {
        code: areas_by_osm_id[depot.osm_area] for code, depot in DEPOTS.items() if depot.osm_area in areas_by_osm_id
    }
    runs, stabled = _observed_runs(timelines, observed_feed, areas)
    logger.info("%d depot runs observed", len(runs))

    fastest_cache: dict[tuple[tuple[str, ...], tuple[str, ...]], list[tuple[str, ...]]] = {}
    for run in runs:
        sources, targets = _ends(run, observed_feed, network, depot_stops.stop_ids_by_code)
        along = path_along_track(network, run.pieces, sources, targets, CORRIDOR_METRES)
        if (tuple(sources), tuple(targets)) not in fastest_cache:
            fastest_cache[(tuple(sources), tuple(targets))] = network.fastest_paths(sources, targets)

        run.candidates = [*([along] if along else []), *fastest_cache[(tuple(sources), tuple(targets))]]

    sequences = {path for paths in planned.values() for path in paths}
    sequences |= {candidate for run in runs for candidate in run.candidates}
    builder = ShapeBuilder(archive, feed, network.stops, BUDAPEST_OSM_RELATION)
    shapes = {
        sequence: [(point.lat, point.lon) for point in shape.points]
        for sequence, shape in builder.build(sorted(sequences), SHAPE_ID_PREFIX).items()
    }

    report = _report(planned, runs, stabled, alerts, shapes, network, observed_feed, feed, depot_stops.stop_ids_by_code)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    verdicts = Counter(pair["verdict"] for pair in report["pairs"])
    print(
        f"{len(report['pairs'])} pairs observed ({', '.join(f'{n} {v}' for v, n in sorted(verdicts.items()))}), "
        f"{len(report['not_in_sheet'])} observed pairs not in the sheet, {len(report['unobserved'])} sheet pairs "
        f"never observed; written to {out}"
    )


def _planned_paths(
    chains: Sequence[Chain], network: TramNetwork, finder: PathFinder
) -> dict[PairKey, dict[tuple[str, ...], PlannedPath]]:
    """Each chain's whole path from terminus to depot or the other way, its runs without passengers included."""
    planned: dict[PairKey, dict[tuple[str, ...], PlannedPath]] = defaultdict(dict)
    for chain in chains:
        depot_code = chain.rows[-1].to_code if chain.activity == "FG" else chain.rows[0].from_code
        if not depot_code.startswith(DEPOT_CODE_PREFIX):
            continue

        stop_ids: list[str] = []
        statuses = set()
        try:
            for row in chain.rows:
                resolution = finder.resolve(
                    row.from_code, row.from_name, row.to_code, row.to_name, row.end_seconds - row.start_seconds
                )
                statuses.add(resolution.status)
                joint = 1 if stop_ids and stop_ids[-1] == resolution.stop_ids[0] else 0
                stop_ids.extend(resolution.stop_ids[joint:])
        except UnknownStopError as error:
            logger.warning("Leaving out %s %s's chain: %s", chain.route_id, chain.vehicle_number, error)
            continue

        terminus = network.stops[stop_ids[0] if chain.activity == "FG" else stop_ids[-1]].name
        key = PairKey(chain.activity, terminus, depot_code)
        path = planned[key].setdefault(tuple(stop_ids), PlannedPath(tuple(stop_ids)))
        path.statuses |= statuses
        path.route_ids.add(chain.route_id)
        path.vehicle_numbers.add(chain.vehicle_number)
        path.row_kinds.add("".join("I" if row.carries_passengers else "N" for row in chain.rows))

    return dict(planned)


def _observed_runs(
    timelines: dict[str, Timeline], observed_feed: TramFeed, areas: dict[str, Area]
) -> tuple[list[ObservedRun], list[dict]]:
    """The vehicles' runs between a depot and their trips. A trip ending or starting in the depot's grounds, such as
    one at a depot terminus, has no run to check, and a run calling at another depot on the way isn't a depot run."""

    def trip_ends(trip_id: str) -> tuple[LatLon, LatLon] | None:
        trip_stops = observed_feed.trip_stops.get(trip_id)
        if trip_stops is None:
            return None

        first, last = observed_feed.stops.get(trip_stops.stop_ids[0]), observed_feed.stops.get(trip_stops.stop_ids[-1])
        if first is None or last is None:
            return None

        return (first.lat, first.lon), (last.lat, last.lon)

    runs = []
    stabled = []
    unseen_runs = 0
    runs_via_other_depots = 0
    for vehicle_id, timeline in timelines.items():
        depot_stays = []
        for stay in find_stays(timeline):
            depot_code = _depot_containing(stay, areas)
            if depot_code is not None:
                depot_stays.append((depot_code, stay))
            elif stay.seen and timeline.timestamps[stay.last] - timeline.timestamps[stay.first] >= STABLED_SECONDS:
                stabled.append(
                    {
                        "vehicle": vehicle_id,
                        "lat": round(stay.lat, 6),
                        "lon": round(stay.lon, 6),
                        "from": _clock(timeline.timestamps[stay.first]),
                        "to": _clock(timeline.timestamps[stay.last]),
                    }
                )

        merged = _merged(depot_stays, timeline, areas)
        code_by_stay = {stay: code for code, stay in merged}
        for leg in legs_around_stays(timeline, [stay for _, stay in merged], trip_ends, LEG_MAX_SECONDS):
            trip = observed_feed.trips[leg.trip_id]
            block = trip.block_parts
            trip_stops = observed_feed.trip_stops[leg.trip_id]
            terminus = observed_feed.stops[trip_stops.stop_ids[-1] if leg.into_stay else trip_stops.stop_ids[0]]
            depot_code = code_by_stay[leg.stay]
            area = areas[depot_code]
            if area.contains((terminus.lat, terminus.lon), DEPOT_SURROUNDINGS_METRES):
                continue

            samples = _trimmed(timeline.samples(leg.first, leg.last), area, leg.into_stay)
            other_areas = [other for code, other in areas.items() if code != depot_code]
            if any(_seconds_inside(samples, other) >= CALL_AT_DEPOT_SECONDS for other in other_areas):
                runs_via_other_depots += 1
                continue

            pieces = split_at_gaps(samples, UNSEEN_GAP_SECONDS)
            if _seen_metres(pieces) < SEEN_RUN_METRES:
                unseen_runs += 1
                continue

            runs.append(
                ObservedRun(
                    vehicle_id=vehicle_id,
                    leg=leg,
                    key=PairKey("FG" if leg.into_stay else "GF", terminus.name, depot_code),
                    route_id=block[1] if block is not None else trip.route_id,
                    start=timeline.timestamps[leg.first],
                    end=timeline.timestamps[leg.last],
                    pieces=pieces,
                    candidates=[],
                )
            )

    logger.info(
        "Left out %d depot runs seen too little to check and %d that called at another depot on the way",
        unseen_runs,
        runs_via_other_depots,
    )

    return runs, stabled


def _seconds_inside(samples: list[tuple[int, LatLon]], area: Area) -> int:
    """How long the vehicle was seen on the area's grounds, counting each sample until the next."""
    return sum(
        later - earlier
        for (earlier, point), (later, _) in zip(samples, samples[1:], strict=False)
        if area.contains(point) and later - earlier <= UNSEEN_GAP_SECONDS
    )


def _seen_metres(pieces: list[list[LatLon]]) -> float:
    return sum(metres_between(*a, *b) for piece in pieces for a, b in zip(piece, piece[1:], strict=False))


def _depot_containing(stay: Stay, areas: dict[str, Area]) -> str | None:
    return next(
        (code for code, area in areas.items() if area.contains((stay.lat, stay.lon), DEPOT_BUFFER_METRES)), None
    )


def _merged(depot_stays: list[tuple[str, Stay]], timeline: Timeline, areas: dict[str, Area]) -> list[tuple[str, Stay]]:
    """Consecutive stays in one depot as one, when the vehicle never left the depot's surroundings in between."""
    merged: list[tuple[str, Stay]] = []
    for code, stay in depot_stays:
        if merged and merged[-1][0] == code:
            previous = merged[-1][1]
            stayed_near = all(
                areas[code].contains(timeline.position(index), DEPOT_SURROUNDINGS_METRES)
                for index in range(previous.last, stay.first + 1)
            )
            if stayed_near:
                merged[-1] = (
                    code,
                    Stay(previous.first, stay.last, stay.lat, stay.lon, previous.arrival_seen, stay.departure_seen),
                )
                continue

        merged.append((code, stay))

    return merged


def _trimmed(samples: list[tuple[int, LatLon]], area: Area, into_depot: bool) -> list[tuple[int, LatLon]]:
    """The track without its part on the depot's grounds, keeping the first sample inside: from where it last enters
    them on the way in, up to where it first leaves them on the way out."""
    outside = [index for index, (_, point) in enumerate(samples) if not area.contains(point, DEPOT_BUFFER_METRES)]
    if not outside:
        return samples

    return samples[: outside[-1] + 2] if into_depot else samples[max(0, outside[0] - 1) :]


def _ends(
    run: ObservedRun, observed_feed: TramFeed, network: TramNetwork, gate_stop_ids: dict[str, str]
) -> tuple[list[str], list[str]]:
    """The network stops a run's path may start and end at: the trip's terminus platform, else the platforms of its
    name, and the depot's gate."""
    trip_stops = observed_feed.trip_stops[run.leg.trip_id]
    terminus_id = trip_stops.stop_ids[-1] if run.leg.into_stay else trip_stops.stop_ids[0]
    if terminus_id in network.served_stop_ids:
        terminus = [terminus_id]
    else:
        terminus = sorted(
            stop_id for stop_id in network.served_stop_ids if network.stops[stop_id].name == run.key.terminus
        )

    gate = [gate_stop_ids[run.key.depot_code]]

    return (terminus, gate) if run.leg.into_stay else (gate, terminus)


def _report(
    planned: dict[PairKey, dict[tuple[str, ...], PlannedPath]],
    runs: list[ObservedRun],
    stabled: list[dict],
    alerts: list[ObservedAlert],
    shapes: dict[tuple[str, ...], list[LatLon]],
    network: TramNetwork,
    observed_feed: TramFeed,
    feed: TramFeed,
    gate_stop_ids: dict[str, str],
) -> dict:
    track_alerts = [alert for alert in alerts if alert.effect in TRACK_EFFECTS]
    runs_by_key: dict[PairKey, list[ObservedRun]] = defaultdict(list)
    for run in runs:
        runs_by_key[run.key].append(run)

    used_alert_ids: set[str] = set()
    pairs, not_in_sheet = [], []
    for key in sorted(runs_by_key):
        paths = list(planned.get(key, {}).values())
        observed_paths: dict[tuple[str, ...], dict] = {}
        run_entries = []
        for run in sorted(runs_by_key[key], key=lambda run: run.start):
            planned_fits = [fit(run.pieces, shapes[path.stop_ids]) for path in paths]
            best_planned = min(range(len(paths)), key=lambda index: planned_fits[index].score) if paths else None
            others = [candidate for candidate in run.candidates if candidate not in {path.stop_ids for path in paths}]
            other_fits = [fit(run.pieces, shapes[candidate]) for candidate in others]

            entry: dict = {
                "vehicle": run.vehicle_id,
                "line": _line_name(run.route_id, observed_feed, feed),
                "trip_id": run.leg.trip_id,
                "start": _clock(run.start),
                "end": _clock(run.end),
                "track": [_thinned(piece, TRACK_POINTS_IN_REPORT) for piece in run.pieces],
                "partial": not run.leg.stay.seen or len(run.pieces) > 1,
            }
            if best_planned is not None:
                entry["planned_index"] = best_planned
                entry["planned_fit"] = _fit_entry(planned_fits[best_planned])

            if best_planned is not None and planned_fits[best_planned].matches:
                entry["verdict"] = "match"
                entry["partial"] = entry["partial"] or planned_fits[best_planned].spanned < 0.8
            elif others and _fits_better(other_fits, planned_fits, best_planned):
                best_other = min(range(len(others)), key=lambda index: other_fits[index].score)
                observed = observed_paths.setdefault(
                    others[best_other], {"stop_ids": others[best_other], "runs": 0, "fits": []}
                )
                observed["runs"] += 1
                observed["fits"].append(other_fits[best_other])
                entry["observed_path"] = others[best_other]
                entry["observed_fit"] = _fit_entry(other_fits[best_other])
                entry["verdict"] = "mismatch" if other_fits[best_other].matches else "off_network"
                if not paths:
                    entry["verdict"] = "not_in_sheet" if other_fits[best_other].matches else "off_network"
            else:
                entry["verdict"] = "off_network"

            passed = set(paths[best_planned].stop_ids) if best_planned is not None else set()
            passed |= set(entry.get("observed_path", ()))
            run_alerts = _alerts_on(run, passed, track_alerts, observed_feed)
            entry["alerts"] = [alert.alert_id for alert in run_alerts]
            used_alert_ids |= set(entry["alerts"])
            run_entries.append(entry)

        observed_list = sorted(observed_paths.values(), key=lambda observed: -observed["runs"])
        index_of_observed = {observed["stop_ids"]: index for index, observed in enumerate(observed_list)}
        for entry in run_entries:
            if "observed_path" in entry:
                entry["observed_index"] = index_of_observed[entry.pop("observed_path")]

        route_ids = {run.route_id for run in runs_by_key[key]}
        pair = _pair_header(key, route_ids, observed_feed, feed)
        pair["planned"] = [_planned_entry(path, shapes, network, observed_feed, feed) for path in paths]
        pair["observed_paths"] = [
            {
                **_stops_entry(observed["stop_ids"], shapes, network),
                "runs": observed["runs"],
                "fits_well": all(observed_fit.matches for observed_fit in observed["fits"]),
            }
            for observed in observed_list
        ]
        pair["runs"] = run_entries
        pair["counts"] = dict(Counter(entry["verdict"] for entry in run_entries))
        pair["counts"]["disrupted"] = sum(1 for entry in run_entries if entry["alerts"])
        pair["counts"]["partial"] = sum(1 for entry in run_entries if entry["partial"])
        pair["verdict"] = _pair_verdict(run_entries)
        (pairs if paths else not_in_sheet).append(pair)

    unobserved = []
    for key in sorted(set(planned) - set(runs_by_key)):
        route_ids = {route_id for path in planned[key].values() for route_id in path.route_ids}
        pair = _pair_header(key, route_ids, observed_feed, feed)
        pair["planned"] = [_planned_entry(path, shapes, network, observed_feed, feed) for path in planned[key].values()]
        planned_stops = {stop_id for path in planned[key] for stop_id in path}
        pair["alerts"] = [alert.alert_id for alert in track_alerts if alert.stop_ids & planned_stops]
        used_alert_ids |= set(pair["alerts"])
        unobserved.append(pair)

    return {
        "gates": {
            code: {"stop_id": stop_id, "lat": network.stops[stop_id].lat, "lon": network.stops[stop_id].lon}
            for code, stop_id in gate_stop_ids.items()
        },
        "pairs": pairs,
        "not_in_sheet": not_in_sheet,
        "unobserved": unobserved,
        "stabled_elsewhere": stabled,
        "alerts": [
            {
                "id": alert.alert_id,
                "header": alert.header,
                "effect": alert.effect,
                "lines": sorted({observed_feed.routes.get(route_id, route_id) for route_id in alert.route_ids}),
                "stop_ids": sorted(alert.stop_ids),
                "first_seen": _clock(alert.first_seen),
                "last_seen": _clock(alert.last_seen),
                "periods": [
                    [_clock(start) if start else None, _clock(end) if end else None] for start, end in alert.periods
                ],
            }
            for alert in alerts
            if alert.alert_id in used_alert_ids
        ],
    }


def _alerts_on(
    run: ObservedRun, passed: set[str], track_alerts: list[ObservedAlert], observed_feed: TramFeed
) -> list[ObservedAlert]:
    """The alerts active during the run that close or move a stop on its path or near its track, or, naming no stop,
    its line."""
    active = [alert for alert in track_alerts if alert.active_during(run.start, run.end)]
    alert_stop_ids = {stop_id for alert in active for stop_id in alert.stop_ids}
    near = stops_near_track(observed_feed.stops, alert_stop_ids, run.pieces, ALERT_STOP_METRES) | passed

    return [
        alert
        for alert in active
        if alert.stop_ids & near or (not alert.stop_ids and run.leg.route_id in alert.route_ids)
    ]


def _fits_better(other_fits: list[Fit], planned_fits: list[Fit], best_planned: int | None) -> bool:
    """Whether another path fits the track better than the sheet's best one, so it may be what the tram ran. Where
    neither fits, the track shows something no path explains, such as a loop past the last stop or a stretch seen
    there and back, and the cheapest path near it would only mislead."""
    best = min(other_fits, key=lambda result: result.score)
    if best_planned is None:
        return True

    return best.score < planned_fits[best_planned].score


def _pair_verdict(run_entries: list[dict]) -> str:
    undisrupted = [entry for entry in run_entries if not entry["alerts"]]
    if not undisrupted:
        return "disrupted"

    verdicts = {entry["verdict"] for entry in undisrupted}
    for verdict in ("mismatch", "off_network", "not_in_sheet"):
        if verdict in verdicts:
            return verdict

    return "match"


def _pair_header(key: PairKey, route_ids: set[str], observed_feed: TramFeed, feed: TramFeed) -> dict:
    return {
        "key": key.text,
        "activity": key.activity,
        "lines": _line_names(route_ids, observed_feed, feed),
        "terminus": key.terminus,
        "depot_code": key.depot_code,
        "depot": DEPOTS[key.depot_code].name if key.depot_code in DEPOTS else key.depot_code,
    }


def _line_name(route_id: str, observed_feed: TramFeed, feed: TramFeed) -> str:
    return observed_feed.routes.get(route_id) or feed.routes.get(route_id) or route_id


def _line_names(route_ids: set[str], observed_feed: TramFeed, feed: TramFeed) -> list[str]:
    names = {_line_name(route_id, observed_feed, feed) for route_id in route_ids}

    return sorted(names, key=lambda name: (len(name), name))


def _planned_entry(
    path: PlannedPath,
    shapes: dict[tuple[str, ...], list[LatLon]],
    network: TramNetwork,
    observed_feed: TramFeed,
    feed: TramFeed,
) -> dict:
    return {
        **_stops_entry(path.stop_ids, shapes, network),
        "lines": _line_names(path.route_ids, observed_feed, feed),
        "statuses": sorted(path.statuses),
        "vehicle_numbers": sorted(path.vehicle_numbers),
        "row_kinds": sorted(path.row_kinds),
    }


def _stops_entry(stop_ids: tuple[str, ...], shapes: dict[tuple[str, ...], list[LatLon]], network: TramNetwork) -> dict:
    return {
        "stops": [
            {
                "id": stop_id,
                "name": network.stops[stop_id].name,
                "lat": round(network.stops[stop_id].lat, 6),
                "lon": round(network.stops[stop_id].lon, 6),
            }
            for stop_id in stop_ids
        ],
        "shape": _spaced(shapes[stop_ids], SHAPE_POINT_SPACING_METRES),
    }


def _fit_entry(result: Fit) -> dict:
    return {
        "metres": round(result.percentile_metres, 1),
        "coverage": round(result.coverage, 3),
        "spanned": round(result.spanned, 3),
    }


def _thinned(track: list[LatLon], most: int) -> list[list[float]]:
    step = max(1, -(-len(track) // most))
    kept = track[::step]
    if kept[-1] != track[-1]:
        kept.append(track[-1])

    return [[round(lat, 6), round(lon, 6)] for lat, lon in kept]


def _spaced(points: list[LatLon], metres: float) -> list[list[float]]:
    kept = [points[0]]
    for point in points[1:-1]:
        if metres_between(*kept[-1], *point) >= metres:
            kept.append(point)
    kept.append(points[-1])

    return [[round(lat, 6), round(lon, 6)] for lat, lon in kept]


def _clock(timestamp: int) -> str:
    return datetime.datetime.fromtimestamp(timestamp, TIMEZONE).isoformat(timespec="seconds")
