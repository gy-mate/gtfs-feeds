"""The hu_bkv_depot-trips TripUpdates, made from BKK's realtime feeds and the depot feed in PostgreSQL."""

import os

from depot_trips_gtfs.bkv.feed_store import DatabaseChainSource
from depot_trips_gtfs.database import engine_from_environment
from depot_trips_gtfs.realtime.server import RealtimeConfig

FEED_PATHS = (
    "/rt/hu_bkv_depot-trips/TripUpdates.pb",
    # The same, under the path gy-mate.hu/gtfs/rt/… is forwarded with.
    "/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb",
)
TIMEZONE = "Europe/Budapest"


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
    )
