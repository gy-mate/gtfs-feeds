"""What the trams go on with after BKK's trips to termini where runs' last stop is chosen live, and the stop used

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "next_trips",
        sa.Column(
            "service_date",
            sa.Date(),
            sa.ForeignKey("gtfs_schedule.built_days.service_date", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("trip_id", sa.String(), primary_key=True),
        sa.Column("next_trip_id", sa.String(), nullable=False),
        sa.Column("departure_seconds", sa.Integer(), nullable=False),
        schema="gtfs_schedule",
    )
    op.add_column("passed_stops", sa.Column("used_stop_id", sa.String()), schema="gtfs_realtime")


def downgrade() -> None:
    op.drop_column("passed_stops", "used_stop_id", schema="gtfs_realtime")
    op.drop_table("next_trips", schema="gtfs_schedule")
