"""The hu_bkv_depot-trips TripUpdates, made from BKK's realtime feeds."""

import os

from depot_trips_gtfs.realtime.server import RealtimeConfig

FEED_PATHS = (
    "/rt/hu_bkv_depot-trips/TripUpdates.pb",
    # The same, under the path CloudFront forwards from gy-mate.hu/gtfs/rt/….
    "/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb",
)
TIMEZONE = "Europe/Budapest"


def realtime_config(index_location: str | None) -> RealtimeConfig:
    key = os.environ["BKK_API_KEY"]
    realtime_url = os.environ["BKK_REALTIME_URL"]

    return RealtimeConfig(
        trip_updates_url=realtime_url.format(feed="TripUpdates", key=key),
        vehicle_positions_url=realtime_url.format(feed="VehiclePositions", key=key),
        index_location=index_location or f"s3://{os.environ['PUBLIC_BUCKET']}/{os.environ['INDEX_KEY']}",
        feed_paths=FEED_PATHS,
        timezone=TIMEZONE,
    )
