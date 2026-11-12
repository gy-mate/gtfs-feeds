"""The hu_bkv_depot-trips TripUpdates, made from BKK's realtime feeds."""

import os

from depot_trips_gtfs.bkv.build import INDEX_URI
from depot_trips_gtfs.realtime.server import RealtimeConfig

BKK_REALTIME_URL = "https://go.bkk.hu/api/query/v1/ws/gtfs-rt/full/{feed}.pb?key={key}"
FEED_PATHS = (
    "/rt/hu_bkv_depot-trips/TripUpdates.pb",
    # The same, under the path CloudFront forwards from gy-mate.hu/gtfs/rt/….
    "/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb",
)
TIMEZONE = "Europe/Budapest"


def realtime_config(index_location: str | None) -> RealtimeConfig:
    key = os.environ.get("BKK_API_KEY")
    if not key:
        raise SystemExit("Set BKK_API_KEY to a go.bkk.hu API key")

    return RealtimeConfig(
        trip_updates_url=BKK_REALTIME_URL.format(feed="TripUpdates", key=key),
        vehicle_positions_url=BKK_REALTIME_URL.format(feed="VehiclePositions", key=key),
        index_location=index_location or INDEX_URI,
        feed_paths=FEED_PATHS,
        timezone=TIMEZONE,
    )
