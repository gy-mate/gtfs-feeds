"""The last stop shown for a run that ended before its vehicle was seen at a stop chosen live

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("passed_stops", sa.Column("shown_stop_id", sa.String()), schema="gtfs_realtime")


def downgrade() -> None:
    op.drop_column("passed_stops", "shown_stop_id", schema="gtfs_realtime")
