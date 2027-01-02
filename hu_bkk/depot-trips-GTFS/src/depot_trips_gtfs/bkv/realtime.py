"""The hu_bkv_depot-trips TripUpdates, made from BKK's realtime feeds and the depot feed in PostgreSQL."""

import datetime
import logging
import os
from zoneinfo import ZoneInfo

from depot_trips_gtfs.bkv.feed_store import DatabaseChainSource, DatabasePassedStops
from depot_trips_gtfs.bkv.last_stops import LAST_STOP_CHOICES
from depot_trips_gtfs.database import engine_from_environment, upgrade
from depot_trips_gtfs.realtime.server import RealtimeConfig

logger = logging.getLogger(__name__)

FEED_PATHS = (
    "/rt/hu_bkv_depot-trips/TripUpdates.pb",
    # The same, under the path gy-mate.hu/gtfs/rt/… is forwarded with.
    "/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb",
)
TIMEZONE = "Europe/Budapest"
# The realtime server uses yesterday's and today's passed stops; the day before them is kept one day more.
KEPT_PASSED_DAYS = 2


def realtime_config() -> RealtimeConfig:
    engine = engine_from_environment()
    if engine is None:
        raise SystemExit("The realtime feed reads the depot feed from PostgreSQL: set POSTGRES_HOST and its siblings")

    key = os.environ["BKK_API_KEY"]
    realtime_url = os.environ["BKK_REALTIME_URL"]

    return RealtimeConfig(
        trip_updates_url=realtime_url.format(feed="TripUpdates", key=key),
        vehicle_positions_url=realtime_url.format(feed="VehiclePositions", key=key),
        chain_source=DatabaseChainSource(engine),
        feed_paths=FEED_PATHS,
        timezone=TIMEZONE,
        passed_stops=DatabasePassedStops(engine),
        futar_vehicles_url=os.environ["FUTAR_VEHICLES_URL"],
        futar_key=key,
        last_stop_choices=LAST_STOP_CHOICES,
    )


def prune_passed_stops() -> None:
    """Deletes the passed stops of the service days the realtime server no longer uses."""
    engine = engine_from_environment()
    if engine is None:
        raise SystemExit("The passed stops are kept in PostgreSQL: set POSTGRES_HOST and its siblings")

    upgrade(engine)
    today = datetime.datetime.now(ZoneInfo(TIMEZONE)).date()
    before = today - datetime.timedelta(days=KEPT_PASSED_DAYS)
    deleted = DatabasePassedStops(engine).prune(before)
    logger.info("Deleted %d passed stops of the service days before %s", deleted, before)
