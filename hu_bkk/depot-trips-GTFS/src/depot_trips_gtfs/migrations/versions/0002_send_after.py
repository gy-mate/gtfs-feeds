"""The moment each FOI request is sent at

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("foi_requests", sa.Column("send_after", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("foi_requests", "send_after")
