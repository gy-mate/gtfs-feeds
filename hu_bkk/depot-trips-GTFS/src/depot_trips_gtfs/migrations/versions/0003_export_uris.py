"""One archived sheet per day: a request's export URIs and their days

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "foi_requests",
        sa.Column("export_uris", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
    )
    op.add_column(
        "foi_requests",
        sa.Column("sheet_days", postgresql.ARRAY(sa.Date()), nullable=False, server_default="{}"),
    )
    op.execute("UPDATE foi_requests SET export_uris = ARRAY[export_uri] WHERE export_uri IS NOT NULL")
    op.drop_column("foi_requests", "export_uri")


def downgrade() -> None:
    op.add_column("foi_requests", sa.Column("export_uri", sa.String()))
    op.execute("UPDATE foi_requests SET export_uri = export_uris[1]")
    op.drop_column("foi_requests", "sheet_days")
    op.drop_column("foi_requests", "export_uris")
