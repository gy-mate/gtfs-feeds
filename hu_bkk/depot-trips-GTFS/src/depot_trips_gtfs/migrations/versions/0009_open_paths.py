"""What isn't settled about each day's runs' paths, so that builds report it until it is

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-31
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "built_days",
        sa.Column("open_paths", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        schema="gtfs_schedule",
    )


def downgrade() -> None:
    op.drop_column("built_days", "open_paths", schema="gtfs_schedule")
