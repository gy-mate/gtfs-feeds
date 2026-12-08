"""The app's PostgreSQL: its tables, the connection the environment configures, and the migrations."""

import datetime
import os
from pathlib import Path
from typing import Literal

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Date, DateTime, Engine, ForeignKey, Index, String, Text, create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# Any constant shared by every process that migrates: the FOI job, the hourly build and the realtime server.
MIGRATION_LOCK_KEY = 4_220_261_116
# The FOI requests and the mail they receive; the app's error episodes stay in public.
MAIL_SCHEMA = "mail"

type MailVerdict = Literal["valid_export", "invalid_export", "no_attachment", "unknown_recipient"]


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime.datetime: DateTime(timezone=True),
        list[str]: ARRAY(Text),
        list[datetime.date]: ARRAY(Date),
    }


class FoiRequest(Base):
    """One freedom-of-information request to BKV, sent from its own address `<token>@<mail domain>`."""

    __tablename__ = "foi_requests"
    __table_args__ = {"schema": MAIL_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(6), unique=True)
    first_day: Mapped[datetime.date]
    last_day: Mapped[datetime.date]
    created_at: Mapped[datetime.datetime]
    # The moment, chosen when the request may first go, it is sent at.
    send_after: Mapped[datetime.datetime | None]
    sent_at: Mapped[datetime.datetime | None]
    ses_message_id: Mapped[str | None]
    replied_at: Mapped[datetime.datetime | None]
    # The sheets its replies brought, one per day, and those days.
    export_uris: Mapped[list[str]] = mapped_column(default=list)
    sheet_days: Mapped[list[datetime.date]] = mapped_column(default=list)


class ReceivedMail(Base):
    """A mail SES received and stored in S3, and what the app made of it."""

    __tablename__ = "received_mail"
    __table_args__ = {"schema": MAIL_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True)
    s3_uri: Mapped[str] = mapped_column(unique=True)
    message_id: Mapped[str | None]
    received_at: Mapped[datetime.datetime]
    recipient: Mapped[str | None]
    request_id: Mapped[int | None] = mapped_column(ForeignKey(f"{MAIL_SCHEMA}.foi_requests.id"))
    sender: Mapped[str | None]
    subject: Mapped[str | None]
    attachment_names: Mapped[list[str]]
    verdict: Mapped[str]
    forwarded_at: Mapped[datetime.datetime | None]


class ErrorEpisode(Base):
    """One error from when it was first seen until it was resolved; one mail reports it, one reply resolves it."""

    __tablename__ = "error_episodes"
    __table_args__ = (
        Index("one_open_episode_per_kind", "kind", unique=True, postgresql_where=text("resolved_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    command: Mapped[str]
    kind: Mapped[str] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text)
    traceback: Mapped[str] = mapped_column(Text)
    first_seen: Mapped[datetime.datetime]
    last_seen: Mapped[datetime.datetime]
    occurrences: Mapped[int]
    report_ses_message_id: Mapped[str | None]
    resolved_at: Mapped[datetime.datetime | None]
    resolution_ses_message_id: Mapped[str | None]


def engine_from_environment() -> Engine | None:
    """The database POSTGRES_HOST and its siblings name, or None where POSTGRES_HOST is unset (local runs)."""
    host = os.environ.get("POSTGRES_HOST")
    if not host:
        return None

    url = URL.create(
        "postgresql+psycopg",
        username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host=host,
        port=int(os.environ["POSTGRES_PORT"]),
        database=os.environ["POSTGRES_DB"],
    )

    return create_engine(url, pool_pre_ping=True)


def session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(engine, expire_on_commit=False)


def upgrade(engine: Engine) -> None:
    """Migrate to the newest schema; an advisory lock lets processes that start together take turns."""
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        config = alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))

    return config
