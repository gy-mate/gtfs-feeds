"""The depot feed in its own schema, one service day at a time, with the views the zip and the realtime updates read

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

SCHEMA = "gtfs"

FUNCTIONS = """
CREATE FUNCTION gtfs.clock(seconds integer) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT lpad((seconds / 3600)::text, 2, '0') || ':' || lpad((seconds % 3600 / 60)::text, 2, '0') || ':'
        || lpad((seconds % 60)::text, 2, '0')
$$;
"""

# Each (day, BKK service) gets its feed service: days whose trips on that BKK service are identical share one, named
# after the first of them.
FEED_SERVICES = """
CREATE MATERIALIZED VIEW gtfs.feed_services AS
WITH day_services AS (
    SELECT
        c.service_date,
        c.bkk_service_id,
        md5(string_agg(
            ROW(
                t.trip_key, t.route_id, t.trip_headsign, t.block_id, t.shape_id, t.wheelchair_accessible,
                t.bikes_allowed, t.published_from, t.published_to, pattern.stops
            )::text,
            '|' ORDER BY t.trip_key
        )) AS fingerprint
    FROM gtfs.chains c
    JOIN gtfs.trips t ON t.service_date = c.service_date AND t.chain_key = c.chain_key
    CROSS JOIN LATERAL (
        SELECT string_agg(ROW(s.stop_id, s.seconds, s.shape_dist_traveled)::text, ',' ORDER BY s.stop_index) AS stops
        FROM gtfs.trip_stops s
        WHERE s.service_date = t.service_date AND s.trip_key = t.trip_key
    ) pattern
    GROUP BY c.service_date, c.bkk_service_id
)
SELECT
    service_date,
    bkk_service_id,
    bkk_service_id || '_'
        || to_char(min(service_date) OVER (PARTITION BY bkk_service_id, fingerprint), 'YYYYMMDD') AS feed_service_id
FROM day_services;

CREATE UNIQUE INDEX feed_services_day_and_service ON gtfs.feed_services (service_date, bkk_service_id);
"""

# The published trips once each: a merged feed service's trips are taken from its first day.
PUBLISHED_TRIPS = """
CREATE VIEW gtfs.published_trips AS
SELECT DISTINCT ON (fs.feed_service_id, t.trip_suffix)
    fs.feed_service_id,
    fs.feed_service_id || '_' || t.trip_suffix AS feed_trip_id,
    t.service_date,
    t.trip_key,
    t.route_id,
    t.trip_headsign,
    t.block_id,
    t.shape_id,
    t.wheelchair_accessible,
    t.bikes_allowed,
    t.published_from,
    t.published_to
FROM gtfs.trips t
JOIN gtfs.chains c ON c.service_date = t.service_date AND c.chain_key = t.chain_key
JOIN gtfs.feed_services fs ON fs.service_date = c.service_date AND fs.bkk_service_id = c.bkk_service_id
WHERE t.published_from IS NOT NULL AND t.shape_id IS NOT NULL
ORDER BY fs.feed_service_id, t.trip_suffix, t.service_date;

CREATE VIEW gtfs.published_stops AS
SELECT p.feed_trip_id, p.published_from, s.*
FROM gtfs.published_trips p
JOIN gtfs.trip_stops s ON s.service_date = p.service_date AND s.trip_key = p.trip_key
WHERE s.stop_index BETWEEN p.published_from AND p.published_to;
"""

# One view per GTFS file, with its columns in the order of the feed's earlier files, every value as text.
FILE_VIEWS = """
CREATE VIEW gtfs.agency_txt AS
SELECT agency_id, agency_name, agency_url, agency_timezone, coalesce(agency_lang, '') AS agency_lang,
    coalesce(agency_phone, '') AS agency_phone
FROM gtfs.agency
WHERE agency_id IN (
    SELECT agency_id FROM gtfs.routes WHERE route_id IN (SELECT route_id FROM gtfs.published_trips)
);

CREATE VIEW gtfs.routes_txt AS
SELECT coalesce(agency_id, '') AS agency_id, route_id, coalesce(route_short_name, '') AS route_short_name,
    coalesce(route_long_name, '') AS route_long_name, route_type::text AS route_type,
    coalesce(route_desc, '') AS route_desc, coalesce(route_color, '') AS route_color,
    coalesce(route_text_color, '') AS route_text_color, coalesce(route_sort_order::text, '') AS route_sort_order
FROM gtfs.routes
WHERE route_id IN (SELECT route_id FROM gtfs.published_trips);

CREATE VIEW gtfs.stops_txt AS
WITH RECURSIVE used (stop_id) AS (
    SELECT DISTINCT stop_id FROM gtfs.published_stops
    UNION
    SELECT st.parent_station
    FROM used
    JOIN gtfs.stops st ON st.stop_id = used.stop_id
    WHERE coalesce(st.parent_station, '') <> ''
)
SELECT st.stop_id, st.stop_name, st.stop_lat::text AS stop_lat, st.stop_lon::text AS stop_lon,
    coalesce(st.stop_code, '') AS stop_code, coalesce(st.location_type::text, '') AS location_type,
    coalesce(st.location_sub_type, '') AS location_sub_type, coalesce(st.parent_station, '') AS parent_station,
    coalesce(st.wheelchair_boarding::text, '') AS wheelchair_boarding
FROM gtfs.stops st
JOIN used ON used.stop_id = st.stop_id;

CREATE VIEW gtfs.trips_txt AS
SELECT route_id, feed_trip_id AS trip_id, feed_service_id AS service_id, coalesce(trip_headsign, '') AS trip_headsign,
    '' AS direction_id, coalesce(block_id, '') AS block_id, shape_id,
    coalesce(wheelchair_accessible::text, '') AS wheelchair_accessible,
    coalesce(bikes_allowed::text, '') AS bikes_allowed
FROM gtfs.published_trips;

CREATE VIEW gtfs.stop_times_txt AS
SELECT feed_trip_id AS trip_id, stop_id, gtfs.clock(seconds) AS arrival_time, gtfs.clock(seconds) AS departure_time,
    (stop_index - published_from + 1)::text AS stop_sequence, '' AS stop_headsign, '' AS pickup_type,
    '' AS drop_off_type, coalesce(shape_dist_traveled::text, '') AS shape_dist_traveled
FROM gtfs.published_stops;

CREATE VIEW gtfs.shapes_txt AS
SELECT shape_id, shape_pt_sequence::text AS shape_pt_sequence, shape_pt_lat::text AS shape_pt_lat,
    shape_pt_lon::text AS shape_pt_lon, shape_dist_traveled::text AS shape_dist_traveled
FROM gtfs.shape_points
WHERE shape_id IN (SELECT shape_id FROM gtfs.published_trips);

CREATE VIEW gtfs.calendar_dates_txt AS
SELECT feed_service_id AS service_id, to_char(service_date, 'YYYYMMDD') AS date, '1' AS exception_type
FROM gtfs.feed_services
WHERE feed_service_id IN (SELECT feed_service_id FROM gtfs.published_trips);

CREATE VIEW gtfs.feed_info_txt AS
WITH days AS (
    SELECT min(service_date) AS first_day, max(service_date) AS last_day
    FROM gtfs.feed_services
    WHERE feed_service_id IN (SELECT feed_service_id FROM gtfs.published_trips)
)
SELECT to_char(first_day, 'YYYYMMDD') AS feed_start_date, to_char(last_day, 'YYYYMMDD') AS feed_end_date,
    (SELECT bkk_feed_version FROM gtfs.built_days ORDER BY built_at DESC, service_date DESC LIMIT 1)
        || '+sheets' || to_char(first_day, 'YYYYMMDD') || '-' || to_char(last_day, 'YYYYMMDD') AS feed_version
FROM days
WHERE first_day IS NOT NULL;
"""

# Every stop of every run, those passengers can't use too, with the run's chain and the zip's trip_id.
REALTIME_VIEW = """
CREATE VIEW gtfs.realtime_trip_stops AS
SELECT
    t.service_date,
    c.chain_key,
    fs.feed_service_id,
    c.activity,
    c.route_id,
    c.link_trip_id,
    c.link_stop_id,
    c.link_scheduled_seconds,
    t.position,
    fs.feed_service_id || '_' || t.trip_suffix AS feed_trip_id,
    t.published_from,
    t.published_to,
    s.stop_index,
    s.stop_id,
    st.stop_lat::float8 AS stop_lat,
    st.stop_lon::float8 AS stop_lon,
    s.seconds
FROM gtfs.chains c
JOIN gtfs.trips t ON t.service_date = c.service_date AND t.chain_key = c.chain_key
JOIN gtfs.feed_services fs ON fs.service_date = c.service_date AND fs.bkk_service_id = c.bkk_service_id
JOIN gtfs.trip_stops s ON s.service_date = t.service_date AND s.trip_key = t.trip_key
JOIN gtfs.stops st ON st.stop_id = s.stop_id;
"""


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA {SCHEMA}")

    op.create_table(
        "built_days",
        sa.Column("service_date", sa.Date(), primary_key=True),
        sa.Column("sheet_uri", sa.String(), nullable=False),
        sa.Column("sheet_version", sa.String(), nullable=False),
        sa.Column("bkk_feed_version", sa.String(), nullable=False),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False),
        schema=SCHEMA,
    )
    op.create_table(
        "agency",
        sa.Column("agency_id", sa.String(), primary_key=True),
        sa.Column("agency_name", sa.String(), nullable=False),
        sa.Column("agency_url", sa.String(), nullable=False),
        sa.Column("agency_timezone", sa.String(), nullable=False),
        sa.Column("agency_lang", sa.String()),
        sa.Column("agency_phone", sa.String()),
        schema=SCHEMA,
    )
    op.create_table(
        "routes",
        sa.Column("agency_id", sa.String()),
        sa.Column("route_id", sa.String(), primary_key=True),
        sa.Column("route_short_name", sa.String()),
        sa.Column("route_long_name", sa.String()),
        sa.Column("route_type", sa.Integer(), nullable=False),
        sa.Column("route_desc", sa.String()),
        sa.Column("route_color", sa.String()),
        sa.Column("route_text_color", sa.String()),
        sa.Column("route_sort_order", sa.Integer()),
        schema=SCHEMA,
    )
    op.create_table(
        "stops",
        sa.Column("stop_id", sa.String(), primary_key=True),
        sa.Column("stop_name", sa.String(), nullable=False),
        sa.Column("stop_lat", sa.Numeric(), nullable=False),
        sa.Column("stop_lon", sa.Numeric(), nullable=False),
        sa.Column("stop_code", sa.String()),
        sa.Column("location_type", sa.Integer()),
        sa.Column("location_sub_type", sa.String()),
        sa.Column("parent_station", sa.String()),
        sa.Column("wheelchair_boarding", sa.Integer()),
        schema=SCHEMA,
    )
    op.create_table("shapes", sa.Column("shape_id", sa.String(), primary_key=True), schema=SCHEMA)
    op.create_table(
        "shape_points",
        sa.Column(
            "shape_id", sa.String(), sa.ForeignKey(f"{SCHEMA}.shapes.shape_id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("shape_pt_sequence", sa.Integer(), primary_key=True),
        sa.Column("shape_pt_lat", sa.Numeric(9, 6), nullable=False),
        sa.Column("shape_pt_lon", sa.Numeric(9, 6), nullable=False),
        sa.Column("shape_dist_traveled", sa.Numeric(10, 1), nullable=False),
        schema=SCHEMA,
    )
    op.create_table(
        "chains",
        sa.Column(
            "service_date",
            sa.Date(),
            sa.ForeignKey(f"{SCHEMA}.built_days.service_date", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chain_key", sa.String(), primary_key=True),
        sa.Column("bkk_service_id", sa.String(), nullable=False),
        sa.Column("activity", sa.String(), nullable=False),
        sa.Column("route_id", sa.String(), nullable=False),
        sa.Column("vehicle_number", sa.String(), nullable=False),
        sa.Column("link_trip_id", sa.String()),
        sa.Column("link_stop_id", sa.String()),
        sa.Column("link_scheduled_seconds", sa.Integer()),
        sa.Column("link_same_vehicle_number", sa.Boolean()),
        schema=SCHEMA,
    )
    op.create_table(
        "trips",
        sa.Column("service_date", sa.Date(), primary_key=True),
        sa.Column("trip_key", sa.String(), primary_key=True),
        sa.Column("trip_suffix", sa.String(), nullable=False),
        sa.Column("chain_key", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("route_id", sa.String(), nullable=False),
        sa.Column("trip_headsign", sa.String()),
        sa.Column("block_id", sa.String()),
        sa.Column("shape_id", sa.String(), sa.ForeignKey(f"{SCHEMA}.shapes.shape_id")),
        sa.Column("wheelchair_accessible", sa.Integer()),
        sa.Column("bikes_allowed", sa.Integer()),
        sa.Column("published_from", sa.Integer()),
        sa.Column("published_to", sa.Integer()),
        sa.ForeignKeyConstraint(
            ["service_date", "chain_key"],
            [f"{SCHEMA}.chains.service_date", f"{SCHEMA}.chains.chain_key"],
            ondelete="CASCADE",
        ),
        schema=SCHEMA,
    )
    op.create_index("trips_by_shape", "trips", ["shape_id"], schema=SCHEMA)
    op.create_table(
        "trip_stops",
        sa.Column("service_date", sa.Date(), primary_key=True),
        sa.Column("trip_key", sa.String(), primary_key=True),
        sa.Column("stop_index", sa.Integer(), primary_key=True),
        sa.Column("stop_id", sa.String(), sa.ForeignKey(f"{SCHEMA}.stops.stop_id"), nullable=False),
        sa.Column("seconds", sa.Integer(), nullable=False),
        sa.Column("shape_dist_traveled", sa.Numeric(10, 1)),
        sa.ForeignKeyConstraint(
            ["service_date", "trip_key"],
            [f"{SCHEMA}.trips.service_date", f"{SCHEMA}.trips.trip_key"],
            ondelete="CASCADE",
        ),
        schema=SCHEMA,
    )
    op.create_table(
        "exports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("made_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("feed_version", sa.String(), nullable=False),
        sa.Column("content_sha256", sa.String(), nullable=False),
        schema=SCHEMA,
    )

    for statements in (FUNCTIONS, FEED_SERVICES, PUBLISHED_TRIPS, FILE_VIEWS, REALTIME_VIEW):
        op.execute(statements)


def downgrade() -> None:
    op.execute(f"DROP SCHEMA {SCHEMA} CASCADE")
