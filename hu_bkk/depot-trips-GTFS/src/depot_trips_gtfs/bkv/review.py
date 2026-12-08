"""Lists the depot runs whose path needs a decision in paths.yaml, with the candidates the tram network offers: runs
the network can't settle, and, where the sheets give their route's length (Útv. hossz), runs whose path doesn't fit
it, the paths file's own included."""

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from depot_trips_gtfs.bkv.depots import resolve_depot_stops
from depot_trips_gtfs.bkv.path_overrides import PATHS_FILE
from depot_trips_gtfs.bkv.schedule import run_ends
from depot_trips_gtfs.bkv.sheet import read_sheet
from depot_trips_gtfs.gtfs import GtfsArchive
from depot_trips_gtfs.paths import PathFinder, TramNetwork, UnknownStopError, load_overrides

NEEDS_DECISION = {"ambiguous", "no_path", "unknown_stop", "length_mismatch", "length_off"}
CANDIDATES_IN_REPORT = 8


@dataclass
class RouteSummary:
    """What the sheets' runs along one route between one pair of stops have in common: one per route length, where the
    sheets give it, so a pair with several routes is listed once for each."""

    lines: set[str] = field(default_factory=set)
    minutes: set[int] = field(default_factory=set)
    routing_codes: set[str] = field(default_factory=set)
    days: set[str] = field(default_factory=set)
    runs: int = 0
    passengers: set[str] = field(default_factory=set)
    statuses: set[str] = field(default_factory=set)
    chosen: tuple[str, ...] = ()
    expected_metres: float | None = None


def review_paths(gtfs_path: Path, sheet_paths: Sequence[Path], report_path: Path) -> None:
    sheets = [read_sheet(path) for path in sheet_paths]
    feed = GtfsArchive(gtfs_path).load_tram_feed()
    with httpx.Client(timeout=30) as client:
        depot_stops = resolve_depot_stops(set(feed.stops), client)

    network = TramNetwork(feed, depot_stops.stop_ids_by_code, depot_stops.new_stops, depot_stops.track_joins_by_stop_id)
    finder = PathFinder(network, load_overrides(PATHS_FILE))
    allowances = finder.learn_depot_allowances(run_ends(row) for sheet in sheets for row in sheet.rows)

    routes: dict[tuple[str, str, str, str, int | None], RouteSummary] = defaultdict(RouteSummary)
    candidates_by_route = defaultdict(dict)
    for sheet in sheets:
        for chain in sheet.chains_with_passengers:
            for row in chain.rows_for_predictions:
                key = (row.from_code, row.from_name, row.to_code, row.to_name, row.route_metres)
                route = routes[key]
                route.lines.add(feed.routes.get(row.published_route_id, row.published_route_id))
                route.minutes.add((row.end_seconds - row.start_seconds) // 60)
                route.routing_codes |= {row.routing_code} if row.routing_code else set()
                route.days.add(sheet.reference_date.isoformat())
                route.runs += 1
                route.passengers.add("I" if row.carries_passengers else "N")

                try:
                    resolution = finder.resolve(
                        row.from_code,
                        row.from_name,
                        row.to_code,
                        row.to_name,
                        row.end_seconds - row.start_seconds,
                        row.route_metres,
                    )
                except UnknownStopError:
                    route.statuses.add("unknown_stop")
                    continue

                route.statuses.add(resolution.status)
                if resolution.length_off:
                    route.statuses.add("length_off")
                route.chosen = resolution.stop_ids
                route.expected_metres = resolution.expected_metres
                for candidate in resolution.candidates:
                    candidates_by_route[key].setdefault(candidate.stop_ids, candidate)

    report = []
    for key, route in sorted(routes.items(), key=lambda item: (item[0][1], item[0][3], item[0][4] or 0)):
        from_code, from_name, to_code, to_name, sheet_metres = key
        candidates = sorted(candidates_by_route[key].values(), key=lambda candidate: candidate.seconds)
        report.append(
            {
                "from_code": from_code,
                "from_name": from_name,
                "to_code": to_code,
                "to_name": to_name,
                "sheet_metres": sheet_metres,
                "routing_codes": sorted(route.routing_codes),
                "depot_allowance_metres": round(
                    sum(allowances.get(stop_id, 0.0) for stop_id in {*route.chosen[:1], *route.chosen[-1:]})
                ),
                "chosen": list(route.chosen),
                "expected_metres": round(route.expected_metres) if route.expected_metres is not None else None,
                "lines": sorted(route.lines, key=lambda line: (len(line), line)),
                "scheduled_minutes": sorted(route.minutes),
                "days": sorted(route.days),
                "runs": route.runs,
                "passengers": sorted(route.passengers),
                "statuses": sorted(route.statuses),
                "candidates": [
                    {
                        "minutes": round(candidate.seconds / 60, 1),
                        "metres": round(candidate.metres),
                        "expected_metres": round(finder.expected_metres(candidate)),
                        "fits": sheet_metres is not None and finder.fits(candidate, sheet_metres),
                        "stops": [
                            {
                                "stop_id": stop_id,
                                "name": network.stops[stop_id].name,
                                "lat": network.stops[stop_id].lat,
                                "lon": network.stops[stop_id].lon,
                            }
                            for stop_id in candidate.stop_ids
                        ],
                        "lines_per_hop": list(candidate.lines_per_hop),
                    }
                    for candidate in candidates[:CANDIDATES_IN_REPORT]
                ],
            }
        )

    report_path.write_text(
        json.dumps({"depot_allowances": _named(allowances, network), "routes": report}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    needing_decision = [entry for entry in report if NEEDS_DECISION & set(entry["statuses"])]
    print(f"{len(report)} routes, {len(needing_decision)} need a decision; written to {report_path}")


def _named(allowances: dict[str, float], network: TramNetwork) -> dict[str, int]:
    return {f"{network.stops[gate].name} ({gate})": round(metres) for gate, metres in sorted(allowances.items())}
