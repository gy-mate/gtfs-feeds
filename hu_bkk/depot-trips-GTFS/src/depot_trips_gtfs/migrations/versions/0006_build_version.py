"""The build logic each day was built with, and the line each realtime trip is published under

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

REALTIME_VIEW = """
CREATE OR REPLACE VIEW gtfs.realtime_trip_stops AS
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
    s.seconds,
    t.route_id AS trip_route_id
FROM gtfs.chains c
JOIN gtfs.trips t ON t.service_date = c.service_date AND t.chain_key = c.chain_key
JOIN gtfs.feed_services fs ON fs.service_date = c.service_date AND fs.bkk_service_id = c.bkk_service_id
JOIN gtfs.trip_stops s ON s.service_date = t.service_date AND s.trip_key = t.trip_key
JOIN gtfs.stops st ON st.stop_id = s.stop_id;
"""


def upgrade() -> None:
    # Days built before the build had a version are version 1.
    op.add_column(
        "built_days", sa.Column("build_version", sa.Integer(), nullable=False, server_default="1"), schema="gtfs"
    )
    op.execute(REALTIME_VIEW)


def downgrade() -> None:
    op.execute("DROP VIEW gtfs.realtime_trip_stops")
    op.execute(REALTIME_VIEW.replace(",\n    t.route_id AS trip_route_id", ""))
    op.drop_column("built_days", "build_version", schema="gtfs")
