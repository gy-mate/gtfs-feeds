"""The app's PostgreSQL: its tables, the connection the environment configures, and the migrations."""

import datetime
import decimal
import os
from pathlib import Path
from typing import Literal

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    URL,
    Date,
    DateTime,
    Engine,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# Any constant shared by every process that migrates: the FOI job, the hourly build and the realtime server.
MIGRATION_LOCK_KEY = 4_220_261_116
# The FOI requests and the mail they receive; the app's error episodes stay in public.
MAIL_SCHEMA = "mail"
# The depot feed, one service day at a time, and the views the zip and the realtime updates are made from.
GTFS_SCHEMA = "gtfs_schedule"
# What the realtime server observes: when the depot runs' vehicles passed their stops.
GTFS_REALTIME_SCHEMA = "gtfs_realtime"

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
    # The report's subject, which its reply repeats; None for episodes from before it was kept.
    subject: Mapped[str | None]
    message: Mapped[str] = mapped_column(Text)
    traceback: Mapped[str] = mapped_column(Text)
    first_seen: Mapped[datetime.datetime]
    last_seen: Mapped[datetime.datetime]
    occurrences: Mapped[int]
    report_ses_message_id: Mapped[str | None]
    resolved_at: Mapped[datetime.datetime | None]
    resolution_ses_message_id: Mapped[str | None]


class BuiltDay(Base):
    """One service day of the depot feed, built from that day's sheet and BKK's feed; the rows of the tables below
    that carry its service_date belong to it."""

    __tablename__ = "built_days"
    __table_args__ = {"schema": GTFS_SCHEMA}

    service_date: Mapped[datetime.date] = mapped_column(primary_key=True)
    sheet_uri: Mapped[str]
    # The sheet's S3 ETag, or a local file's sha256: a changed sheet makes the day be built again.
    sheet_version: Mapped[str]
    bkk_feed_version: Mapped[str]
    built_at: Mapped[datetime.datetime]
    # The build logic's version (bkv.build.BUILD_VERSION): a day built with another is built again while it can be.
    build_version: Mapped[int] = mapped_column(default=1)
    # What isn't settled about its passenger runs' paths (bkv.open_paths.OpenPath), kept as later builds, which don't
    # build the day again, still report it.
    open_paths: Mapped[list[dict]] = mapped_column(JSONB, default=list)


class FeedAgency(Base):
    __tablename__ = "agency"
    __table_args__ = {"schema": GTFS_SCHEMA}

    agency_id: Mapped[str] = mapped_column(primary_key=True)
    agency_name: Mapped[str]
    agency_url: Mapped[str]
    agency_timezone: Mapped[str]
    agency_lang: Mapped[str | None]
    agency_phone: Mapped[str | None]


class FeedRoute(Base):
    __tablename__ = "routes"
    __table_args__ = {"schema": GTFS_SCHEMA}

    agency_id: Mapped[str | None]
    route_id: Mapped[str] = mapped_column(primary_key=True)
    route_short_name: Mapped[str | None]
    route_long_name: Mapped[str | None]
    route_type: Mapped[int]
    route_desc: Mapped[str | None]
    route_color: Mapped[str | None]
    route_text_color: Mapped[str | None]
    route_sort_order: Mapped[int | None]


class FeedStop(Base):
    """BKK's stops the feed uses and BKV's depot gates; coordinates are kept with the digits they were given in."""

    __tablename__ = "stops"
    __table_args__ = {"schema": GTFS_SCHEMA}

    stop_id: Mapped[str] = mapped_column(primary_key=True)
    stop_name: Mapped[str]
    stop_lat: Mapped[decimal.Decimal] = mapped_column(Numeric)
    stop_lon: Mapped[decimal.Decimal] = mapped_column(Numeric)
    stop_code: Mapped[str | None]
    location_type: Mapped[int | None]
    location_sub_type: Mapped[str | None]
    parent_station: Mapped[str | None]
    wheelchair_boarding: Mapped[int | None]


class FeedShape(Base):
    __tablename__ = "shapes"
    __table_args__ = {"schema": GTFS_SCHEMA}

    # BKV_DEPOT_<digest of its stops>: its points are rewritten whenever the shape is built.
    shape_id: Mapped[str] = mapped_column(primary_key=True)


class FeedShapePoint(Base):
    __tablename__ = "shape_points"
    __table_args__ = {"schema": GTFS_SCHEMA}

    shape_id: Mapped[str] = mapped_column(
        ForeignKey(f"{GTFS_SCHEMA}.shapes.shape_id", ondelete="CASCADE"), primary_key=True
    )
    shape_pt_sequence: Mapped[int] = mapped_column(primary_key=True)
    shape_pt_lat: Mapped[decimal.Decimal] = mapped_column(Numeric(9, 6))
    shape_pt_lon: Mapped[decimal.Decimal] = mapped_column(Numeric(9, 6))
    shape_dist_traveled: Mapped[decimal.Decimal] = mapped_column(Numeric(10, 1))


class FeedChain(Base):
    """A vehicle's depot runs on one service day and BKK service, with the regular trip it meets."""

    __tablename__ = "chains"
    __table_args__ = {"schema": GTFS_SCHEMA}

    service_date: Mapped[datetime.date] = mapped_column(
        ForeignKey(f"{GTFS_SCHEMA}.built_days.service_date", ondelete="CASCADE"), primary_key=True
    )
    chain_key: Mapped[str] = mapped_column(primary_key=True)
    bkk_service_id: Mapped[str]
    activity: Mapped[str]
    route_id: Mapped[str]
    vehicle_number: Mapped[str]
    link_trip_id: Mapped[str | None]
    link_stop_id: Mapped[str | None]
    link_scheduled_seconds: Mapped[int | None]
    link_same_vehicle_number: Mapped[bool | None]


class FeedTrip(Base):
    """One run of a chain: published when passengers may use part of it, internal otherwise."""

    __tablename__ = "trips"
    __table_args__ = (
        ForeignKeyConstraint(
            ["service_date", "chain_key"],
            [f"{GTFS_SCHEMA}.chains.service_date", f"{GTFS_SCHEMA}.chains.chain_key"],
            ondelete="CASCADE",
        ),
        {"schema": GTFS_SCHEMA},
    )

    service_date: Mapped[datetime.date] = mapped_column(primary_key=True)
    # <BKK service_id>_<trip_suffix>; the feed's trip_id is <feed service_id>_<trip_suffix>.
    trip_key: Mapped[str] = mapped_column(primary_key=True)
    trip_suffix: Mapped[str]
    chain_key: Mapped[str]
    position: Mapped[int]
    route_id: Mapped[str]
    trip_headsign: Mapped[str | None]
    block_id: Mapped[str | None]
    shape_id: Mapped[str | None] = mapped_column(ForeignKey(f"{GTFS_SCHEMA}.shapes.shape_id"))
    wheelchair_accessible: Mapped[int | None]
    bikes_allowed: Mapped[int | None]
    # The stops passengers may use, as indexes into trip_stops; none for an internal run.
    published_from: Mapped[int | None]
    published_to: Mapped[int | None]


class FeedTripStop(Base):
    """Every stop of a run, those passengers can't use included."""

    __tablename__ = "trip_stops"
    __table_args__ = (
        ForeignKeyConstraint(
            ["service_date", "trip_key"],
            [f"{GTFS_SCHEMA}.trips.service_date", f"{GTFS_SCHEMA}.trips.trip_key"],
            ondelete="CASCADE",
        ),
        {"schema": GTFS_SCHEMA},
    )

    service_date: Mapped[datetime.date] = mapped_column(primary_key=True)
    trip_key: Mapped[str] = mapped_column(primary_key=True)
    stop_index: Mapped[int] = mapped_column(primary_key=True)
    stop_id: Mapped[str] = mapped_column(ForeignKey(f"{GTFS_SCHEMA}.stops.stop_id"))
    seconds: Mapped[int]
    # Along the trip's shape, for the published stops.
    shape_dist_traveled: Mapped[decimal.Decimal | None] = mapped_column(Numeric(10, 1))


class FeedNextTrip(Base):
    """What a tram goes on with after a trip of BKK's to a terminus where runs' last stop is chosen live
    (bkv.last_stops): the next trip of its block."""

    __tablename__ = "next_trips"
    __table_args__ = {"schema": GTFS_SCHEMA}

    service_date: Mapped[datetime.date] = mapped_column(
        ForeignKey(f"{GTFS_SCHEMA}.built_days.service_date", ondelete="CASCADE"), primary_key=True
    )
    # Both are BKK's trip IDs.
    trip_id: Mapped[str] = mapped_column(primary_key=True)
    next_trip_id: Mapped[str]
    departure_seconds: Mapped[int]


class FeedExport(Base):
    """A zip written from the tables and uploaded, one row each time it came out different."""

    __tablename__ = "exports"
    __table_args__ = {"schema": GTFS_SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True)
    made_at: Mapped[datetime.datetime]
    feed_version: Mapped[str]
    content_sha256: Mapped[str]


class RealtimePassedStop(Base):
    """When a depot run's vehicle passed one of its stops, as the realtime server first measured it."""

    __tablename__ = "passed_stops"
    __table_args__ = {"schema": GTFS_REALTIME_SCHEMA}

    service_date: Mapped[datetime.date] = mapped_column(primary_key=True)
    # The feed's trip_id.
    trip_id: Mapped[str] = mapped_column(primary_key=True)
    # The stop's index among all of the trip's stops, those passengers can't use included.
    stop_index: Mapped[int] = mapped_column(primary_key=True)
    passed_at: Mapped[datetime.datetime]
    # For a last stop chosen live, the stop the vehicle really stood at, once known.
    used_stop_id: Mapped[str | None]
    # For one whose vehicle wasn't seen there by the run's end, the stop the updates showed last.
    shown_stop_id: Mapped[str | None]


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
