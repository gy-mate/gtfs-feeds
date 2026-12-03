"""Lists the depot runs whose path needs a decision in paths.yaml, with the candidates the tram network offers."""

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from depot_trips_gtfs.bkv.depots import resolve_depot_stops
from depot_trips_gtfs.bkv.path_overrides import PATHS_FILE
from depot_trips_gtfs.bkv.sheet import read_sheet
from depot_trips_gtfs.gtfs import GtfsArchive
from depot_trips_gtfs.paths import PathFinder, TramNetwork, UnknownStopError, load_overrides


@dataclass
class PairSummary:
    """What the sheet's runs between one pair of stops have in common."""

    lines: set[str] = field(default_factory=set)
    minutes: set[int] = field(default_factory=set)
    runs: int = 0
    passengers: set[str] = field(default_factory=set)
    statuses: set[str] = field(default_factory=set)


def review_paths(gtfs_path: Path, sheet_path: Path, report_path: Path) -> None:
    sheet = read_sheet(sheet_path)
    feed = GtfsArchive(gtfs_path).load_tram_feed()
    with httpx.Client(timeout=30) as client:
        depot_stops = resolve_depot_stops(set(feed.stops), client)

    network = TramNetwork(feed, depot_stops.stop_ids_by_code, depot_stops.new_stops, depot_stops.track_joins_by_stop_id)
    finder = PathFinder(network, load_overrides(PATHS_FILE))

    pairs: dict[tuple[str, str, str, str], PairSummary] = defaultdict(PairSummary)
    candidates_by_pair = defaultdict(dict)
    for chain in sheet.chains_with_passengers:
        for row in chain.rows_for_predictions:
            key = (row.from_code, row.from_name, row.to_code, row.to_name)
            pair = pairs[key]
            pair.lines.add(feed.routes.get(row.route_id, row.route_id))
            pair.minutes.add((row.end_seconds - row.start_seconds) // 60)
            pair.runs += 1
            pair.passengers.add("I" if row.carries_passengers else "N")

            try:
                resolution = finder.resolve(
                    row.from_code, row.from_name, row.to_code, row.to_name, row.end_seconds - row.start_seconds
                )
            except UnknownStopError:
                pair.statuses.add("unknown_stop")
                continue

            pair.statuses.add(resolution.status)
            for candidate in resolution.candidates:
                candidates_by_pair[key].setdefault(candidate.stop_ids, candidate)

    report = []
    for key, pair in sorted(pairs.items(), key=lambda item: (item[0][1], item[0][3])):
        from_code, from_name, to_code, to_name = key
        candidates = sorted(candidates_by_pair[key].values(), key=lambda candidate: candidate.seconds)
        report.append(
            {
                "from_code": from_code,
                "from_name": from_name,
                "to_code": to_code,
                "to_name": to_name,
                "lines": sorted(pair.lines, key=lambda line: (len(line), line)),
                "scheduled_minutes": sorted(pair.minutes),
                "runs": pair.runs,
                "passengers": sorted(pair.passengers),
                "statuses": sorted(pair.statuses),
                "candidates": [
                    {
                        "minutes": round(candidate.seconds / 60, 1),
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
                    for candidate in candidates[:8]
                ],
            }
        )

    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    needing_decision = [entry for entry in report if {"ambiguous", "no_path", "unknown_stop"} & set(entry["statuses"])]
    print(f"{len(report)} pairs, {len(needing_decision)} need a decision; written to {report_path}")
