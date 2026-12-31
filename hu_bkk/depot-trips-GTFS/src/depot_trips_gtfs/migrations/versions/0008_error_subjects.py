"""The subject each error was mailed with, which the reply about its end repeats

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-31
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("error_episodes", sa.Column("subject", sa.String()))


def downgrade() -> None:
    op.drop_column("error_episodes", "subject")
