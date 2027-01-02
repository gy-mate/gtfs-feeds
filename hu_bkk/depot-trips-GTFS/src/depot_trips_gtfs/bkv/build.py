"""Builds gtfs_hu_bkv_depot-trips.zip from BKK's feed and BKV's day sheets, keeping the feed in PostgreSQL.

Every run:
1. fetches BKK's static feed;
2. processes it with the sheets of the days not built yet, or built from another sheet or BKK feed: days already
   past are never built again, so they stay after BKK's feed drops them. Their shapes follow OSM's tram tracks as they
   were when the feed's first trip starts, and nothing is stored while no Overpass server can be read;
3. loads those days into the database, drops the days before the rolling window, and reports the paths of the coming
   runs that need a decision (open_paths.py);
4. writes the zip from the database's views, and uploads it when it changed and gtfsclean and MobilityData's GTFS
   validator find no error in it (feed_checks.py).
The realtime server reads the same database.
"""

import datetime
import hashlib
import logging
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from depot_trips_gtfs.bkv.depots import resolve_depot_stops, stop_rows, tram_network
from depot_trips_gtfs.bkv.feed_store import BkkRows, FeedStore, ProcessedDay, SheetSource, content_sha256
from depot_trips_gtfs.bkv.last_stops import LAST_STOP_CHOICES
from depot_trips_gtfs.bkv.on_tracks import TrackFitter
from depot_trips_gtfs.bkv.open_paths import open_paths, report_open_paths
from depot_trips_gtfs.bkv.path_overrides import PATHS_FILE, load_shape_hops
from depot_trips_gtfs.bkv.schedule import ChainOnService, chains_on_services, next_trips, run_ends
from depot_trips_gtfs.bkv.sheet import read_sheet
from depot_trips_gtfs.database import BuiltDay, engine_from_environment, upgrade
from depot_trips_gtfs.feed_checks import feed_errors
from depot_trips_gtfs.gtfs import GtfsArchive, Stop, TramFeed, write_feed
from depot_trips_gtfs.notify import utc_now
from depot_trips_gtfs.outage import reading_bkk_schedule_feed
from depot_trips_gtfs.paths import PathFinder, load_overrides
from depot_trips_gtfs.shapes import Course, Shape, ShapeBuilder
from depot_trips_gtfs.storage import download_http, list_objects, local_copy
from depot_trips_gtfs.storage import upload as upload_file

logger = logging.getLogger(__name__)

FEED_NAME = "gtfs_hu_bkv_depot-trips.zip"

LOCAL_TIMEZONE = ZoneInfo("Europe/Budapest")
# The zip keeps the days from this many before today.
ROLLING_PAST_DAYS = 30
# Raised whenever the build makes a day's trips differently, so the days BKK's feed still covers are built again.
# 2: paths chosen by the sheets' route lengths; runs under the line they run as; services by MR száma.
# 3: runs to and from line 23's and line 1's termini (011491, 011575) take those termini's own stops.
# 4: each run published once a day, on its vehicle's service, where several of the day's services match it.
# 5: shapes follow OSM's tram tracks again, and the tracks chosen in shape_hops.yaml; P08 and P15 corrected
#    (December audit).
# 6: runs start and end on the platforms the trams use at Nagykőrösi út / Határ út, Hidegkuti Nándor Stadion,
#    Bosnyák tér and Magdolna utca (December audit).
# 7: P01 down the Buda embankment for Útv. vez. QC89.
# 8: runs whose sheet names a timetable BKK's feed lacks go on their line's services of the day (line 4/6 from
#    11 Dec 2026).
# 9: a shape drawn again replaces its stored points (builds 5–7 had kept the old ones under the new ones).
# 10: the Christmas tram's pull-in Közvágóhíd H → Zugló kocsiszín takes its own path, not line 1 and the line 3/69 stops
#     at the Erzsébet királyné útja underpass (straight-line hops review Q2).
# 11: shapes over OSM's tram tracks no longer turn back over a switch where there is another way; the straight-line hops
#     run along the tracks picked for them, and line 24's pull-ins to Száva kocsiszín down Mester utca, as recorded.
# 12: shapes turn only on switches, keep to the right-hand track and join stops at a right angle; line 4/6 pull-ins run
#     straight on at Orczy tér, Szépilona's runs end and start at Budagyöngye, Baross's use its northwest exit, and
#     Száva's pull-outs pass 008377 without F01452.
# 13: runs leave out platforms the trams don't pass (F01454 from 009632), and end on the track of their regular trip;
#     line 4/6 pull-outs run by the siding at Magdolna utca to F01297, line 1's pull-ins from Etele út start at 066459,
#     runs from and to Bécsi út / Vörösvári út by Árpád híd use the stops where the trams wait, and line 62A's pull-in
#     to Száva kocsiszín starts at F02831.
BUILD_VERSION = 13
SHEET_SUFFIX = ".xlsx"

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
    built_days: list[datetime.date]
    window: tuple[datetime.date, datetime.date]
    uploaded: bool


def build_and_upload(gtfs: str | None, sheets: str | None, out_dir: Path | None, upload: bool) -> BuildResult:
    engine = engine_from_environment()
    if engine is None:
        raise SystemExit("The build keeps the feed in PostgreSQL: set POSTGRES_HOST and its siblings")

    upgrade(engine)
    store = FeedStore(engine)
    now = utc_now()
    today = now.astimezone(LOCAL_TIMEZONE).date()
    window_start = today - datetime.timedelta(days=ROLLING_PAST_DAYS)

    with tempfile.TemporaryDirectory() as downloads:
        downloads_dir = Path(downloads)

        # 1. Fetch.
        if gtfs:
            gtfs_path = Path(gtfs)
        else:
            with reading_bkk_schedule_feed():
                gtfs_path = download_http(os.environ["BKK_GTFS_URL"], downloads_dir / "budapest_gtfs.zip")

        archive = GtfsArchive(gtfs_path)
        bkk_feed_version = _feed_version(archive)

        # 2. Process.
        sources = list_sheets(sheets or exports_prefix_uri())
        todo = days_to_process(sources, store.built_days(), today, archive.coverage(), bkk_feed_version, window_start)
        processed = process(archive, todo, downloads_dir, store.first_departures(window_start), now)

        # 3. Load.
        store.load(
            processed.days,
            processed.feed,
            processed.stops,
            processed.shapes,
            processed.bkk_rows,
            bkk_feed_version,
            window_start,
            now,
            BUILD_VERSION,
        )
        window = store.window()
        if window is None:
            raise RuntimeError(f"No sheet for any day from {window_start} to the end of BKK's feed")

        report_open_paths(store.open_paths(today), now)

        # 4. Export.
        files = store.files(FEED_INFO)
        feed_path = (out_dir or downloads_dir / "out") / FEED_NAME
        feed_path.parent.mkdir(parents=True, exist_ok=True)
        write_feed(feed_path, files)
        uploaded = upload and _upload_if_changed(store, files, feed_path, now)

        logger.info(
            "Built %d days; the feed holds %s – %s, %d trips%s",
            len(processed.days),
            *window,
            len(files["trips.txt"][1]),
            ", uploaded" if uploaded else "",
        )

        return BuildResult(feed_path, [day.sheet.day for day in processed.days], window, uploaded)


def exports_prefix_uri() -> str:
    """Where the FOI replies' sheets are archived: FOI_EXPORT_KEY up to its {day}."""
    return f"s3://{os.environ['PUBLIC_BUCKET']}/{os.environ['FOI_EXPORT_KEY'].split('{day}')[0]}"


def list_sheets(location: str) -> list[SheetSource]:
    """The sheets under an s3:// prefix, named by FOI_EXPORT_KEY, or in a local folder, each with its day."""
    if location.startswith("s3://"):
        before, after = os.environ["FOI_EXPORT_KEY"].split("{day}")
        pattern = re.compile(re.escape(before) + r"(\d{4}-\d{2}-\d{2})" + re.escape(after) + "$")
        sources = []
        for uri, etag in list_objects(location):
            match = pattern.search(uri)
            if match:
                sources.append(SheetSource(datetime.date.fromisoformat(match.group(1)), uri, etag))

        return sources

    sources_by_day = {}
    for path in sorted(Path(location).glob(f"*{SHEET_SUFFIX}")):
        source = SheetSource(read_sheet(path).reference_date, str(path), hashlib.sha256(path.read_bytes()).hexdigest())
        sources_by_day[source.day] = source

    return list(sources_by_day.values())


def days_to_process(
    sources: list[SheetSource],
    built: dict[datetime.date, BuiltDay],
    today: datetime.date,
    coverage: tuple[datetime.date, datetime.date],
    bkk_feed_version: str,
    window_start: datetime.date,
    build_version: int | None = None,
) -> list[SheetSource]:
    """Today and later: the days not built yet, or built from another sheet or BKK feed. Earlier days: those never
    built, or built with older build logic, that BKK's feed still covers; the rest stay as they were built."""
    build_version = BUILD_VERSION if build_version is None else build_version
    coverage_start, coverage_end = coverage
    todo = []
    for source in sources:
        if not window_start <= source.day <= coverage_end:
            continue

        known = built.get(source.day)
        outdated = known is None or known.build_version != build_version
        if source.day >= today:
            changed = outdated or (known.sheet_version, known.bkk_feed_version) != (source.version, bkk_feed_version)
            if changed:
                todo.append(source)
        elif outdated and source.day >= coverage_start:
            todo.append(source)

    return sorted(todo, key=lambda source: source.day)


@dataclass
class Processed:
    days: list[ProcessedDay]
    feed: TramFeed | None
    stops: dict[str, Stop]
    shapes: dict[Course, Shape]
    bkk_rows: BkkRows


def process(
    archive: GtfsArchive,
    todo: list[SheetSource],
    downloads_dir: Path,
    stored_departures: Mapping[datetime.date, int],
    now: datetime.datetime,
) -> Processed:
    """Each day's chains on the BKK services running that day, and the shapes of their published trips, over OSM's
    tracks as they were when the feed's first trip starts. stored_departures: when the first published trip of each day
    built earlier starts, in seconds past midnight."""
    if not todo:
        return Processed([], None, {}, {}, BkkRows([], [], []))

    feed = archive.load_tram_feed()
    with httpx.Client(timeout=30) as client:
        depot_stops = resolve_depot_stops(set(feed.stops), client)

    network = tram_network(feed, depot_stops)
    finder = PathFinder(network, load_overrides(PATHS_FILE))
    services_by_day = defaultdict(set)
    for service_id, dates in feed.service_dates.items():
        for date in dates:
            services_by_day[date].add(service_id)

    sheets = []
    for source in todo:
        sheet = read_sheet(local_copy(source.uri, downloads_dir / f"sheet-{source.day}{SHEET_SUFFIX}"))
        if sheet.reference_date != source.day:
            logger.warning(
                "%s is the sheet of %s, not of %s; leaving it out", source.uri, sheet.reference_date, source.day
            )
            continue

        sheets.append((source, sheet))

    allowances = finder.learn_depot_allowances(run_ends(row) for _, sheet in sheets for row in sheet.rows)
    if allowances:
        logger.info(
            "Track inside the depots: %s",
            ", ".join(f"{network.stops[gate].name} {metres:.0f} m" for gate, metres in sorted(allowances.items())),
        )

    # BKK's trips end at either stop of these termini, whichever its feed names.
    chosen_stops = {stop.stop_id for choice in LAST_STOP_CHOICES for stop in (choice.usual, choice.other)}
    days = []
    for source, sheet in sheets:
        running = services_by_day[source.day]
        chains = chains_on_services(sheet, feed, network, finder, depot_stops.publishing_rules, running)
        days.append(ProcessedDay(source, chains, next_trips=next_trips(feed, running, chosen_stops)))
        logger.info("Processed %s: %d chains", source.day, len(chains))

    tracks_as_of = min(feed_start(days, stored_departures) or now, now)
    logger.info(
        "Drawing shapes over OSM's tracks as of %s", f"{tracks_as_of.astimezone(LOCAL_TIMEZONE):%Y-%m-%d %H:%M}"
    )
    builder = ShapeBuilder(archive, feed, network.stops, BUDAPEST_OSM_RELATION, load_shape_hops(), tracks_as_of)
    fitter = TrackFitter(builder, feed, network.stops)
    for day in days:
        fitter.fit(day.chains)

    courses = {trip.course for day in days for chain in day.chains for trip in chain.trips if trip.published}
    shapes = builder.build(courses, SHAPE_ID_PREFIX)
    days = [replace(day, open_paths=open_paths(day.chains, builder.straight_hops, finder, feed.routes)) for day in days]

    return Processed(days, feed, network.stops, shapes, _bkk_rows(archive, days, stop_rows(depot_stops)))


def feed_start(days: list[ProcessedDay], stored_departures: Mapping[datetime.date, int]) -> datetime.datetime | None:
    """When the first published trip of the feed starts: of the days just processed, and of those built earlier that
    they don't replace. None while no day has one."""
    departures = {day: [seconds] for day, seconds in stored_departures.items()}
    for day in days:
        departures[day.sheet.day] = [
            trip.times[trip.published_part][0] for chain in day.chains for trip in chain.trips if trip.published
        ]

    return min(
        (
            datetime.datetime.combine(day, datetime.time(), LOCAL_TIMEZONE).astimezone(datetime.UTC)
            + datetime.timedelta(seconds=min(seconds))
            for day, seconds in departures.items()
            if seconds
        ),
        default=None,
    )


def _bkk_rows(archive: GtfsArchive, days: list[ProcessedDay], depot_stop_rows: list[dict[str, str]]) -> BkkRows:
    """BKK's rows the processed days use: their routes and those routes' agency, their stops and the stations above
    them, and BKV's depot gates."""
    chains: list[ChainOnService] = [chain for day in days for chain in day.chains]
    route_ids = {trip.published_route_id for chain in chains for trip in chain.trips}
    stop_ids = {stop_id for chain in chains for trip in chain.trips for stop_id in trip.stop_ids}

    routes = [row for row in archive.rows("routes.txt") if row["route_id"] in route_ids]
    agency_ids = {row.get("agency_id", "") for row in routes}
    agency = [row for row in archive.rows("agency.txt") if row["agency_id"] in agency_ids]

    stops_by_id = {row["stop_id"]: row for row in archive.rows("stops.txt")}
    stops_by_id |= {row["stop_id"]: row for row in depot_stop_rows}
    wanted = set()
    pending = [stop_id for stop_id in stop_ids if stop_id in stops_by_id]
    while pending:
        stop_id = pending.pop()
        if stop_id in wanted:
            continue

        wanted.add(stop_id)
        parent = stops_by_id[stop_id].get("parent_station", "")
        if parent and parent in stops_by_id:
            pending.append(parent)

    return BkkRows(agency, routes, [stops_by_id[stop_id] for stop_id in sorted(wanted)])


def _feed_version(archive: GtfsArchive) -> str:
    if "feed_info.txt" not in archive.names():
        return ""

    return next(iter(archive.rows("feed_info.txt")), {}).get("feed_version", "")


def _upload_if_changed(store: FeedStore, files: dict, feed_path: Path, now: datetime.datetime) -> bool:
    sha256 = content_sha256(files)
    if sha256 == store.last_export_sha256():
        logger.info("The feed hasn't changed; not uploading it")

        return False

    errors = feed_errors(feed_path)
    for error in errors:
        logger.error("Not uploading the feed: %s", error, extra={"mail_subject": "Feed not uploaded: check failed"})
    if errors:
        return False

    upload_file(feed_path, f"s3://{os.environ['PUBLIC_BUCKET']}/{os.environ['FEED_KEY']}", "application/zip")
    feed_info_rows = files["feed_info.txt"][1]
    store.record_export(feed_info_rows[0]["feed_version"] if feed_info_rows else "", sha256, now)

    return True
