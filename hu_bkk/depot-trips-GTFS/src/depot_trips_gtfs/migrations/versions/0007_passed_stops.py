"""The gtfs schema becomes gtfs_schedule, and gtfs_realtime keeps when the depot runs' vehicles passed their stops

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Views, the materialized view and foreign keys refer to their tables by OID, and gtfs.clock's body names no
    # schema, so they all follow the rename.
    op.execute("ALTER SCHEMA gtfs RENAME TO gtfs_schedule")
    op.execute("CREATE SCHEMA gtfs_realtime")
    op.create_table(
        "passed_stops",
        sa.Column("service_date", sa.Date(), primary_key=True),
        sa.Column("trip_id", sa.String(), primary_key=True),
        sa.Column("stop_index", sa.Integer(), primary_key=True),
        sa.Column("passed_at", sa.DateTime(timezone=True), nullable=False),
        schema="gtfs_realtime",
    )


def downgrade() -> None:
    op.drop_table("passed_stops", schema="gtfs_realtime")
    op.execute("DROP SCHEMA gtfs_realtime")
    op.execute("ALTER SCHEMA gtfs_schedule RENAME TO gtfs")
