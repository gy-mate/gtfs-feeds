"""Builds gtfs_hu_bkv_depot-trips.zip and the index the realtime feed reads, from BKK's feed and BKV's sheet."""

import datetime
import json
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import boto3
import httpx

from depot_trips_gtfs.bkv.depots import resolve_depot_stops, stop_rows
from depot_trips_gtfs.bkv.path_overrides import PATHS_FILE
from depot_trips_gtfs.bkv.schedule import ChainOnService, RunTrip, chains_on_services
from depot_trips_gtfs.bkv.sheet import read_sheet
from depot_trips_gtfs.gtfs import GtfsArchive, Stop, TramFeed, format_clock, write_feed
from depot_trips_gtfs.paths import PathFinder, TramNetwork, load_overrides
from depot_trips_gtfs.shapes import Shape, ShapeBuilder

logger = logging.getLogger(__name__)

BKK_GTFS_URL = "https://go.bkk.hu/api/static/v1/public-gtfs/budapest_gtfs.zip"
SHEET_URI = "s3://example-public-bucket/BKV/Kocsisz ni menetek 2026.10.30.xlsx"
FEED_URI = "s3://example-public-bucket/gtfs_hu_bkv_depot-trips.zip"
INDEX_URI = "s3://example-public-bucket/rt/hu_bkv_depot-trips/depot-trips.json"
FEED_NAME = "gtfs_hu_bkv_depot-trips.zip"
INDEX_NAME = "depot-trips.json"

BUDAPEST_OSM_RELATION = 37244
SHAPE_ID_PREFIX = "BKV_DEPOT_"
FEED_INFO = {
    "feed_publisher_name": "Máté Gyöngyösi",
    "feed_publisher_url": "https://github.com/gy-mate/gtfs-feeds",
    "feed_contact_url": "https://gy-mate.hu",
    "feed_lang": "hu",
}


@dataclass(frozen=True)
class BuildResult:
    feed_path: Path
    index_path: Path
    published_trips: int
    internal_trips: int


def build(gtfs_path: Path, sheet_path: Path, out_dir: Path) -> BuildResult:
    sheet = read_sheet(sheet_path)
    archive = GtfsArchive(gtfs_path)
    feed = archive.load_tram_feed()
    with httpx.Client(timeout=30) as client:
        depot_stops = resolve_depot_stops(set(feed.stops), client)

    network = TramNetwork(feed, depot_stops.stop_ids_by_code, depot_stops.new_stops, depot_stops.track_joins_by_stop_id)
    finder = PathFinder(network, load_overrides(PATHS_FILE))
    instances = chains_on_services(sheet, feed, network, finder, depot_stops.publishing_rules)

    published = [(instance, trip) for instance in instances for trip in instance.trips if trip.published]
    sequences = [_published_stop_ids(trip) for _, trip in published]
    shapes = ShapeBuilder(archive, feed, network.stops, BUDAPEST_OSM_RELATION).build(sequences, SHAPE_ID_PREFIX)

    out_dir.mkdir(parents=True, exist_ok=True)
    feed_path = out_dir / FEED_NAME
    used_service_ids = {instance.service_id for instance, _ in published}
    files = _feed_files(
        archive, feed, network.stops, published, shapes, used_service_ids, stop_rows(depot_stops), sheet.reference_date
    )
    write_feed(feed_path, files)

    index_path = out_dir / INDEX_NAME
    index_path.write_text(json.dumps(_index(instances, feed, network.stops), ensure_ascii=False), encoding="utf-8")

    internal = sum(1 for instance in instances for trip in instance.trips if not trip.published)
    logger.info(
        "Wrote %s: %d published trips; %d internal trips in %s", feed_path, len(published), internal, index_path
    )

    return BuildResult(feed_path, index_path, len(published), internal)


def build_and_upload(gtfs: str | None, sheet: str | None, out_dir: Path | None, upload: bool) -> BuildResult:
    """Fetch BKK's feed and the sheet where no local file is given, build, and upload when asked."""
    with tempfile.TemporaryDirectory() as downloads:
        downloads_dir = Path(downloads)
        gtfs_path = Path(gtfs) if gtfs else _download_http(BKK_GTFS_URL, downloads_dir / "budapest_gtfs.zip")
        sheet_path = _local(sheet or SHEET_URI, downloads_dir / "sheet.xlsx")
        result = build(gtfs_path, sheet_path, out_dir or downloads_dir / "out")

        if upload:
            _upload(result.feed_path, FEED_URI, "application/zip")
            _upload(result.index_path, INDEX_URI, "application/json")

        return result


def _published_stop_ids(trip: RunTrip) -> tuple[str, ...]:
    return trip.stop_ids[trip.published_part]


def _feed_files(
    archive: GtfsArchive,
    feed: TramFeed,
    stops: dict[str, Stop],
    published: list[tuple[ChainOnService, RunTrip]],
    shapes: dict[tuple[str, ...], Shape],
    service_ids: set[str],
    new_depot_stop_rows: list[dict[str, str]],
    reference_date: datetime.date,
) -> dict:
    trip_rows, stop_time_rows = [], []
    for instance, trip in published:
        stop_ids = _published_stop_ids(trip)
        times = trip.times[trip.published_part]
        shape = shapes[stop_ids]
        linked = feed.trips.get(instance.link.trip_id) if instance.link else None
        hours, minutes = divmod(trip.row.start_seconds // 60, 60)

        trip_rows.append(
            {
                "route_id": trip.row.route_id,
                "trip_id": trip.trip_id,
                "service_id": instance.service_id,
                "trip_headsign": stops[stop_ids[-1]].name,
                "block_id": f"{instance.service_id[:6]}_{trip.row.route_id}_{trip.row.vehicle_number}_{trip.row.activity}{hours:02}{minutes:02}",
                "shape_id": shape.shape_id,
                "wheelchair_accessible": linked.wheelchair_accessible if linked else "",
                "bikes_allowed": linked.bikes_allowed if linked else "",
            }
        )
        for sequence, (stop_id, seconds, distance) in enumerate(
            zip(stop_ids, times, shape.stop_distances, strict=True), start=1
        ):
            stop_time_rows.append(
                {
                    "trip_id": trip.trip_id,
                    "stop_id": stop_id,
                    "arrival_time": format_clock(seconds),
                    "departure_time": format_clock(seconds),
                    "stop_sequence": str(sequence),
                    "shape_dist_traveled": f"{distance:.1f}",
                }
            )

    used_stop_ids = {row["stop_id"] for row in stop_time_rows}
    stop_rows_out = _stops_with_parents(archive, used_stop_ids) + [
        row for row in new_depot_stop_rows if row["stop_id"] in used_stop_ids
    ]
    route_rows = [
        row for row in archive.rows("routes.txt") if row["route_id"] in {row["route_id"] for row in trip_rows}
    ]
    agency_rows = [
        row
        for row in archive.rows("agency.txt")
        if row["agency_id"] in {row.get("agency_id", "") for row in route_rows}
    ]
    shape_rows = [
        {
            "shape_id": shape.shape_id,
            "shape_pt_sequence": str(sequence),
            "shape_pt_lat": f"{point.lat:.6f}",
            "shape_pt_lon": f"{point.lon:.6f}",
            "shape_dist_traveled": f"{point.distance:.1f}",
        }
        for shape in sorted(
            {shape.shape_id: shape for shape in shapes.values()}.values(), key=lambda shape: shape.shape_id
        )
        for sequence, point in enumerate(shape.points, start=1)
    ]

    files = {
        "agency.txt": (archive.header("agency.txt"), agency_rows),
        "routes.txt": (archive.header("routes.txt"), route_rows),
        "stops.txt": (archive.header("stops.txt"), stop_rows_out),
        "trips.txt": (archive.header("trips.txt"), trip_rows),
        "stop_times.txt": (archive.header("stop_times.txt"), stop_time_rows),
        "shapes.txt": (archive.header("shapes.txt"), shape_rows),
    }
    files |= _calendar_files(archive, service_ids)
    files["feed_info.txt"] = _feed_info(archive, feed, service_ids, reference_date)

    return files


def _stops_with_parents(archive: GtfsArchive, stop_ids: set[str]) -> list[dict[str, str]]:
    stops = {row["stop_id"]: row for row in archive.rows("stops.txt")}
    wanted = set()
    pending = [stop_id for stop_id in stop_ids if stop_id in stops]
    while pending:
        stop_id = pending.pop()
        if stop_id in wanted:
            continue

        wanted.add(stop_id)
        parent = stops[stop_id].get("parent_station", "")
        if parent and parent in stops:
            pending.append(parent)

    return [stops[stop_id] for stop_id in sorted(wanted)]


def _calendar_files(archive: GtfsArchive, service_ids: set[str]) -> dict:
    files = {}
    for name in ("calendar.txt", "calendar_dates.txt"):
        if name in archive.names():
            files[name] = (
                archive.header(name),
                [row for row in archive.rows(name) if row["service_id"] in service_ids],
            )

    return files


def _feed_info(archive: GtfsArchive, feed: TramFeed, service_ids: set[str], reference_date: datetime.date) -> tuple:
    dates = sorted(date for service_id in service_ids for date in feed.service_dates.get(service_id, ()))
    bkk_version = (
        next(iter(archive.rows("feed_info.txt")), {}).get("feed_version", "")
        if "feed_info.txt" in archive.names()
        else ""
    )
    row = FEED_INFO | {
        "feed_start_date": dates[0].strftime("%Y%m%d") if dates else "",
        "feed_end_date": dates[-1].strftime("%Y%m%d") if dates else "",
        "feed_version": f"{bkk_version}+sheet{reference_date:%Y%m%d}",
    }
    header = [*FEED_INFO, "feed_start_date", "feed_end_date", "feed_version"]

    return header, [row]


def _index(instances: list[ChainOnService], feed: TramFeed, stops: dict[str, Stop]) -> dict:
    """What the realtime feed needs: each vehicle chain on each service, its linked regular trip, and its trips."""
    return {
        "generated": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "chains": [
            {
                "service_id": instance.service_id,
                "dates": sorted(date.isoformat() for date in feed.service_dates.get(instance.service_id, ())),
                "activity": instance.chain.activity,
                "route_id": instance.chain.route_id,
                "vehicle_number": instance.chain.vehicle_number,
                "link": (
                    {
                        "trip_id": instance.link.trip_id,
                        "stop_id": instance.link.stop_id,
                        "scheduled_seconds": instance.link.scheduled_seconds,
                        "same_vehicle_number": instance.link.same_vehicle_number,
                    }
                    if instance.link
                    else None
                ),
                "trips": [
                    {
                        "trip_id": trip.trip_id,
                        "published_from": trip.published_from,
                        "published_to": trip.published_to,
                        "stops": [
                            [stop_id, stops[stop_id].lat, stops[stop_id].lon, seconds]
                            for stop_id, seconds in zip(trip.stop_ids, trip.times, strict=True)
                        ],
                    }
                    for trip in instance.trips
                ],
            }
            for instance in instances
        ],
    }


def _download_http(url: str, target: Path) -> Path:
    with httpx.stream("GET", url, timeout=300, follow_redirects=True) as response:
        response.raise_for_status()
        with target.open("wb") as file:
            for chunk in response.iter_bytes():
                file.write(chunk)

    return target


def _local(location: str, target: Path) -> Path:
    if not location.startswith("s3://"):
        return Path(location)

    parsed = urlparse(location)
    boto3.client("s3").download_file(parsed.netloc, parsed.path.lstrip("/"), str(target))

    return target


def _upload(path: Path, uri: str, content_type: str) -> None:
    parsed = urlparse(uri)
    boto3.client("s3").upload_file(
        str(path), parsed.netloc, parsed.path.lstrip("/"), ExtraArgs={"ContentType": content_type}
    )
    logger.info("Uploaded %s to %s", path.name, uri)
