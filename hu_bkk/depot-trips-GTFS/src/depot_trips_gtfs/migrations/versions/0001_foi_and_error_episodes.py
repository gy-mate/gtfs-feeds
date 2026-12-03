"""FOI requests, the mail they receive, and error episodes

Revision ID: 0001
Revises:
Create Date: 2026-11-16
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "foi_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token", sa.String(6), nullable=False, unique=True),
        sa.Column("first_day", sa.Date(), nullable=False),
        sa.Column("last_day", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("ses_message_id", sa.String()),
        sa.Column("replied_at", sa.DateTime(timezone=True)),
        sa.Column("export_uri", sa.String()),
    )
    op.create_table(
        "received_mail",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("s3_uri", sa.String(), nullable=False, unique=True),
        sa.Column("message_id", sa.String()),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recipient", sa.String()),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("foi_requests.id")),
        sa.Column("sender", sa.String()),
        sa.Column("subject", sa.String()),
        sa.Column("attachment_names", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("verdict", sa.String(), nullable=False),
        sa.Column("forwarded_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "error_episodes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("command", sa.String(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("traceback", sa.Text(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("report_ses_message_id", sa.String()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("resolution_ses_message_id", sa.String()),
    )
    op.create_index(
        "one_open_episode_per_kind",
        "error_episodes",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("one_open_episode_per_kind", table_name="error_episodes")
    op.drop_table("error_episodes")
    op.drop_table("received_mail")
    op.drop_table("foi_requests")
