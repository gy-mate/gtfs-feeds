"""The FOI requests and the mail they receive move into a schema of their own, data included

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA mail")
    # Their id sequences move with them, and received_mail's foreign key keeps pointing at foi_requests.
    op.execute("ALTER TABLE foi_requests SET SCHEMA mail")
    op.execute("ALTER TABLE received_mail SET SCHEMA mail")


def downgrade() -> None:
    op.execute("ALTER TABLE mail.received_mail SET SCHEMA public")
    op.execute("ALTER TABLE mail.foi_requests SET SCHEMA public")
    op.execute("DROP SCHEMA mail")
