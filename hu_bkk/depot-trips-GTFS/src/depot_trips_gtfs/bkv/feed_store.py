"""The depot feed in PostgreSQL's `gtfs_schedule` schema: loading processed service days, and reading the views the
zip and the realtime updates are made from. And the realtime server's passed stops, in `gtfs_realtime`."""

import datetime
import decimal
import hashlib
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import Engine, and_, delete, func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.orm import InstrumentedAttribute

from depot_trips_gtfs.bkv.open_paths import OpenPath
from depot_trips_gtfs.bkv.schedule import ChainOnService, RunTrip, clock_digits, trip_suffix
from depot_trips_gtfs.database import (
    GTFS_SCHEMA,
    Base,
    BuiltDay,
    FeedAgency,
    FeedChain,
    FeedExport,
    FeedNextTrip,
    FeedRoute,
    FeedShape,
    FeedShapePoint,
    FeedStop,
    FeedTrip,
    FeedTripStop,
    RealtimePassedStop,
    session_factory,
)
from depot_trips_gtfs.gtfs import Stop, TramFeed
from depot_trips_gtfs.realtime.predict import IndexChain, IndexLink, IndexStop, IndexTrip, NextTrip, PassedStop
from depot_trips_gtfs.shapes import Course, Shape

logger = logging.getLogger(__name__)

# The GTFS files the zip holds, each made from its view in the gtfs schema, and the order of its rows.
FILE_VIEWS = {
    "agency.txt": ("agency_txt", "agency_id"),
    "routes.txt": ("routes_txt", "route_id"),
    "stops.txt": ("stops_txt", "stop_id"),
    "trips.txt": ("trips_txt", "trip_id"),
    "stop_times.txt": ("stop_times_txt", "trip_id, stop_sequence::int"),
    "shapes.txt": ("shapes_txt", "shape_id, shape_pt_sequence::int"),
    "calendar_dates.txt": ("calendar_dates_txt", "service_id, date"),
    "feed_info.txt": ("feed_info_txt", "feed_version"),
}

type GtfsFiles = dict[str, tuple[list[str], list[dict[str, str]]]]


@dataclass(frozen=True)
class SheetSource:
    """One day's sheet: where it is, and a version that changes when it does (an S3 ETag or a file's sha256)."""

    day: datetime.date
    uri: str
    version: str


@dataclass(frozen=True)
class ProcessedDay:
    sheet: SheetSource
    chains: list[ChainOnService]
    # What isn't settled about its passenger runs' paths.
    open_paths: list[OpenPath] = field(default_factory=list)
    # What the trams go on with after BKK's trips to the termini where runs' last stop is chosen live.
    next_trips: list[NextTrip] = field(default_factory=list)


@dataclass(frozen=True)
class BkkRows:
    """BKK's agency, routes and stops as its feed writes them (BKV's depot gates among the stops)."""

    agency: list[dict[str, str]]
    routes: list[dict[str, str]]
    stops: list[dict[str, str]]


class FeedStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def built_days(self) -> dict[datetime.date, BuiltDay]:
        with session_factory(self.engine)() as session:
            return {day.service_date: day for day in session.scalars(select(BuiltDay))}

    def open_paths(self, first: datetime.date) -> list[tuple[datetime.date, OpenPath]]:
        """What isn't settled about the runs' paths from a day on, each with its service day."""
        query = (
            select(BuiltDay.service_date, BuiltDay.open_paths)
            .where(BuiltDay.service_date >= first)
            .order_by(BuiltDay.service_date)
        )
        with self.engine.connect() as connection:
            return [
                (row.service_date, OpenPath.from_json(stored))
                for row in connection.execute(query)
                for stored in row.open_paths
            ]

    def first_departures(self, window_start: datetime.date) -> dict[datetime.date, int]:
        """When each stored day's first published trip starts, from `window_start` on, in seconds past midnight."""
        query = (
            select(FeedTrip.service_date, func.min(FeedTripStop.seconds).label("first_seconds"))
            .join(
                FeedTripStop,
                and_(
                    FeedTripStop.service_date == FeedTrip.service_date,
                    FeedTripStop.trip_key == FeedTrip.trip_key,
                    FeedTripStop.stop_index == FeedTrip.published_from,
                ),
            )
            .where(FeedTrip.service_date >= window_start)
            .group_by(FeedTrip.service_date)
        )
        with self.engine.connect() as connection:
            return {row.service_date: row.first_seconds for row in connection.execute(query)}

    def load(
        self,
        days: Sequence[ProcessedDay],
        feed: TramFeed | None,
        stops: Mapping[str, Stop],
        shapes: Mapping[Course, Shape],
        bkk: BkkRows,
        bkk_feed_version: str,
        window_start: datetime.date,
        now: datetime.datetime,
        build_version: int = 1,
    ) -> None:
        """In one transaction: replace the processed days and the points of the shapes they use, measure the other days'
        trips along those shapes again, add what else the processed days use, drop the days before the window and the
        shapes nothing uses any more, and merge the days into feed services again."""
        with self.engine.begin() as connection:
            processed_dates = [day.sheet.day for day in days]
            connection.execute(delete(BuiltDay).where(BuiltDay.service_date.in_(processed_dates)))

            _upsert(connection, FeedAgency, [_typed(FeedAgency, row) for row in bkk.agency], "agency_id")
            _upsert(connection, FeedRoute, [_typed(FeedRoute, row) for row in bkk.routes], "route_id")
            _upsert(connection, FeedStop, [_typed(FeedStop, row) for row in bkk.stops], "stop_id")

            used_shapes = {shape.shape_id: shape for shape in shapes.values()}
            if used_shapes:
                connection.execute(
                    upsert(FeedShape).on_conflict_do_nothing(),
                    [{"shape_id": shape_id} for shape_id in used_shapes],
                )
                points = [
                    {
                        "shape_id": shape.shape_id,
                        "shape_pt_sequence": sequence,
                        "shape_pt_lat": _decimal(point.lat, 6),
                        "shape_pt_lon": _decimal(point.lon, 6),
                        "shape_dist_traveled": _decimal(point.distance, 1),
                    }
                    for shape in used_shapes.values()
                    for sequence, point in enumerate(shape.points, start=1)
                ]
                # A shape is named after its stops, so one drawn again along other tracks keeps its ID: its stored
                # points are replaced whole, never merged with the new ones.
                connection.execute(delete(FeedShapePoint).where(FeedShapePoint.shape_id.in_(used_shapes)))
                connection.execute(insert(FeedShapePoint), points)
                _measure_trips_again(connection, used_shapes.values())

            for day in days:
                assert feed is not None
                _insert_day(connection, day, feed, stops, shapes, bkk_feed_version, now, build_version)

            dropped = connection.execute(delete(BuiltDay).where(BuiltDay.service_date < window_start)).rowcount
            if dropped:
                logger.info("Dropped %d days before %s", dropped, window_start)

            connection.execute(
                delete(FeedShape).where(
                    ~FeedShape.shape_id.in_(select(FeedTrip.shape_id).where(FeedTrip.shape_id.is_not(None)))
                )
            )
            connection.execute(text(f"REFRESH MATERIALIZED VIEW {GTFS_SCHEMA}.feed_services"))

    def window(self) -> tuple[datetime.date, datetime.date] | None:
        """The first and last day built, or None while no day is."""
        with self.engine.connect() as connection:
            first, last = connection.execute(
                select(func.min(BuiltDay.service_date), func.max(BuiltDay.service_date))
            ).one()

        return (first, last) if first is not None else None

    def files(self, feed_info: dict[str, str]) -> GtfsFiles:
        """Every GTFS file of the zip from its view; feed_info.txt starts with `feed_info`'s fields."""
        files: GtfsFiles = {}
        with self.engine.connect() as connection:
            for name, (view, order) in FILE_VIEWS.items():
                result = connection.execute(text(f"SELECT * FROM {GTFS_SCHEMA}.{view} ORDER BY {order}"))
                header = list(result.keys())
                rows = [dict(row._mapping) for row in result]
                if name == "feed_info.txt":
                    header = [*feed_info, *header]
                    rows = [feed_info | row for row in rows]

                files[name] = (header, rows)

        return files

    def last_export_sha256(self) -> str | None:
        with self.engine.connect() as connection:
            return connection.scalar(select(FeedExport.content_sha256).order_by(FeedExport.id.desc()).limit(1))

    def record_export(self, feed_version: str, content_sha256: str, now: datetime.datetime) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                insert(FeedExport).values(made_at=now, feed_version=feed_version, content_sha256=content_sha256)
            )


class DatabaseChainSource:
    """The realtime server's chains, read from the gtfs_schedule schema's realtime view."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def version(self) -> str:
        """Changes whenever a day is built again or dropped, or a new zip is uploaded."""
        with self.engine.connect() as connection:
            built = connection.execute(select(func.max(BuiltDay.built_at), func.count())).one()
            exported = connection.scalar(select(func.max(FeedExport.id)))

        return f"{built[0]}/{built[1]}/{exported}"

    def chains(self, first: datetime.date, last: datetime.date) -> list[IndexChain]:
        query = text(
            f"SELECT * FROM {GTFS_SCHEMA}.realtime_trip_stops WHERE service_date BETWEEN :first AND :last "
            "ORDER BY service_date, chain_key, position, stop_index"
        )
        with self.engine.connect() as connection:
            rows = connection.execute(query, {"first": first, "last": last}).all()

        return chains_from_rows(row._mapping for row in rows)

    def next_trips(self, first: datetime.date, last: datetime.date) -> dict[datetime.date, list[NextTrip]]:
        """What the trams go on with after BKK's trips to the termini whose last stop is chosen live."""
        query = select(FeedNextTrip).where(FeedNextTrip.service_date.between(first, last))
        trips: dict[datetime.date, list[NextTrip]] = {}
        with session_factory(self.engine)() as session:
            for row in session.scalars(query):
                trips.setdefault(row.service_date, []).append(
                    NextTrip(row.trip_id, row.next_trip_id, row.departure_seconds)
                )

        return trips


class DatabasePassedStops:
    """When the depot runs' vehicles passed their stops, kept in the gtfs_realtime schema across restarts."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def load(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], dict[int, int]]:
        """The passed stops of the service days from first to last: (day, trip_id) → stop index → Unix time."""
        query = select(RealtimePassedStop).where(RealtimePassedStop.service_date.between(first, last))
        passed: dict[tuple[datetime.date, str], dict[int, int]] = {}
        with session_factory(self.engine)() as session:
            for row in session.scalars(query):
                passed.setdefault((row.service_date, row.trip_id), {})[row.stop_index] = int(row.passed_at.timestamp())

        return passed

    def used_last_stops(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], str]:
        """The stops the runs whose last stop is chosen live really ended at: (day, trip_id) → stop_id."""
        return self._last_stops(RealtimePassedStop.used_stop_id, first, last)

    def shown_last_stops(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], str]:
        """The stops shown last for such runs that ended before their vehicle was seen there, likewise."""
        return self._last_stops(RealtimePassedStop.shown_stop_id, first, last)

    def _last_stops(
        self, column: InstrumentedAttribute[str | None], first: datetime.date, last: datetime.date
    ) -> dict[tuple[datetime.date, str], str]:
        query = select(RealtimePassedStop.service_date, RealtimePassedStop.trip_id, column.label("stop_id")).where(
            RealtimePassedStop.service_date.between(first, last), column.is_not(None)
        )
        with self.engine.connect() as connection:
            return {(row.service_date, row.trip_id): row.stop_id for row in connection.execute(query)}

    def record(self, stops: Sequence[PassedStop]) -> None:
        """Keeps the stops' first measurement: a stop recorded already keeps its time, and its first stop used and shown,
        which may come later."""
        if not stops:
            return

        rows = [
            {
                "service_date": stop.service_date,
                "trip_id": stop.trip_id,
                "stop_index": stop.stop_index,
                "passed_at": datetime.datetime.fromtimestamp(stop.passed_at, datetime.UTC),
                "used_stop_id": stop.used_stop_id,
                "shown_stop_id": stop.shown_stop_id,
            }
            for stop in stops
        ]
        statement = upsert(RealtimePassedStop).values(rows)
        first_known = {
            column.name: func.coalesce(column, statement.excluded[column.name])
            for column in (RealtimePassedStop.used_stop_id, RealtimePassedStop.shown_stop_id)
        }
        with self.engine.begin() as connection:
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["service_date", "trip_id", "stop_index"], set_=first_known
                )
            )

    def prune(self, before: datetime.date) -> int:
        """Deletes the service days before `before`; how many passed stops went."""
        with self.engine.begin() as connection:
            result = connection.execute(delete(RealtimePassedStop).where(RealtimePassedStop.service_date < before))

        return result.rowcount


def chains_from_rows(rows: Iterable) -> list[IndexChain]:
    """IndexChains from realtime_trip_stops rows ordered by day, chain, trip and stop."""
    chains: list[IndexChain] = []
    chain_rows: list = []

    def flush() -> None:
        if chain_rows:
            chains.append(_chain(chain_rows))
            chain_rows.clear()

    for row in rows:
        if chain_rows and (row["service_date"], row["chain_key"]) != (
            chain_rows[0]["service_date"],
            chain_rows[0]["chain_key"],
        ):
            flush()

        chain_rows.append(row)

    flush()

    return chains


def content_sha256(files: GtfsFiles) -> str:
    return hashlib.sha256(json.dumps(files, ensure_ascii=False).encode()).hexdigest()


def _chain(rows: list) -> IndexChain:
    first = rows[0]
    trips = []
    for position in dict.fromkeys(row["position"] for row in rows):
        trip_rows = [row for row in rows if row["position"] == position]
        trips.append(
            IndexTrip(
                trip_rows[0]["feed_trip_id"],
                trip_rows[0]["published_from"],
                trip_rows[0]["published_to"],
                tuple(IndexStop(row["stop_id"], row["stop_lat"], row["stop_lon"], row["seconds"]) for row in trip_rows),
                trip_rows[0]["trip_route_id"],
            )
        )

    link = (
        IndexLink(first["link_trip_id"], first["link_stop_id"], first["link_scheduled_seconds"])
        if first["link_trip_id"] is not None
        else None
    )

    return IndexChain(
        service_id=first["feed_service_id"],
        dates=frozenset({first["service_date"]}),
        activity=first["activity"],
        route_id=first["route_id"],
        link=link,
        trips=tuple(trips),
    )


def _measure_trips_again(connection, shapes: Iterable[Shape]) -> None:
    """Set the stored trips' stop distances to those along the shapes as drawn now. Trips sharing a shape pass the same
    stops; were their distances of different drawings, apps would place some trips' stops wrongly."""
    stop_distances = [
        (shape.shape_id, position, _decimal(distance, 1))
        for shape in shapes
        for position, distance in enumerate(shape.stop_distances)
    ]
    shape_ids, positions, distances = zip(*stop_distances, strict=True)
    connection.execute(
        text(
            f"""
            UPDATE {GTFS_SCHEMA}.trip_stops
            SET shape_dist_traveled = drawn.distance
            FROM {GTFS_SCHEMA}.trips,
                 unnest(
                     CAST(:shape_ids AS text[]), CAST(:positions AS integer[]), CAST(:distances AS numeric[])
                 ) AS drawn (shape_id, position, distance)
            WHERE trips.shape_id = drawn.shape_id
              AND trip_stops.service_date = trips.service_date
              AND trip_stops.trip_key = trips.trip_key
              AND trip_stops.stop_index = trips.published_from + drawn.position
              AND trip_stops.shape_dist_traveled IS DISTINCT FROM drawn.distance
            """
        ),
        {"shape_ids": list(shape_ids), "positions": list(positions), "distances": list(distances)},
    )


def _insert_day(
    connection,
    day: ProcessedDay,
    feed: TramFeed,
    stops: Mapping[str, Stop],
    shapes: Mapping[Course, Shape],
    bkk_feed_version: str,
    now: datetime.datetime,
    build_version: int,
) -> None:
    service_date = day.sheet.day
    connection.execute(
        insert(BuiltDay).values(
            service_date=service_date,
            sheet_uri=day.sheet.uri,
            sheet_version=day.sheet.version,
            bkk_feed_version=bkk_feed_version,
            built_at=now,
            build_version=build_version,
            open_paths=[path.to_json() for path in day.open_paths],
        )
    )

    chain_rows, trip_rows, stop_rows = [], [], []
    for instance in day.chains:
        chain = instance.chain
        chain_key = (
            f"{instance.service_id}_{chain.activity}_{chain.route_id}_{chain.vehicle_number}_"
            f"{clock_digits(chain.rows[0].start_seconds)}"
        )
        link = instance.link
        chain_rows.append(
            {
                "service_date": service_date,
                "chain_key": chain_key,
                "bkk_service_id": instance.service_id,
                "activity": chain.activity,
                "route_id": chain.route_id,
                "vehicle_number": chain.vehicle_number,
                "link_trip_id": link.trip_id if link else None,
                "link_stop_id": link.stop_id if link else None,
                "link_scheduled_seconds": link.scheduled_seconds if link else None,
                "link_same_vehicle_number": link.same_vehicle_number if link else None,
            }
        )
        linked = feed.trips.get(link.trip_id) if link else None

        for position, trip in enumerate(instance.trips):
            shape = shapes[trip.course] if trip.published else None
            trip_rows.append(
                {
                    "service_date": service_date,
                    "trip_key": trip.trip_id,
                    "trip_suffix": trip_suffix(trip.row),
                    "chain_key": chain_key,
                    "position": position,
                    "route_id": trip.published_route_id,
                    "trip_headsign": stops[trip.stop_ids[trip.published_part][-1]].name if trip.published else None,
                    "block_id": _block_id(instance.service_id, trip),
                    "shape_id": shape.shape_id if shape else None,
                    "wheelchair_accessible": _integer(linked.wheelchair_accessible) if linked else None,
                    "bikes_allowed": _integer(linked.bikes_allowed) if linked else None,
                    "published_from": trip.published_from,
                    "published_to": trip.published_to,
                }
            )
            stop_rows.extend(_trip_stop_rows(service_date, trip, shape))

    next_trip_rows = [
        {
            "service_date": service_date,
            "trip_id": trip.trip_id,
            "next_trip_id": trip.next_trip_id,
            "departure_seconds": trip.departure_seconds,
        }
        for trip in day.next_trips
    ]

    for model, rows in (
        (FeedChain, chain_rows),
        (FeedTrip, trip_rows),
        (FeedTripStop, stop_rows),
        (FeedNextTrip, next_trip_rows),
    ):
        if rows:
            connection.execute(insert(model), rows)


def _trip_stop_rows(service_date: datetime.date, trip: RunTrip, shape: Shape | None) -> list[dict]:
    rows = []
    for index, (stop_id, seconds) in enumerate(zip(trip.stop_ids, trip.times, strict=True)):
        distance = None
        if shape is not None and trip.published_from is not None and trip.published_to is not None:
            if trip.published_from <= index <= trip.published_to:
                distance = _decimal(shape.stop_distances[index - trip.published_from], 1)

        rows.append(
            {
                "service_date": service_date,
                "trip_key": trip.trip_id,
                "stop_index": index,
                "stop_id": stop_id,
                "seconds": seconds,
                "shape_dist_traveled": distance,
            }
        )

    return rows


def _block_id(service_id: str, trip: RunTrip) -> str:
    row = trip.row

    return f"{service_id[:6]}_{row.route_id}_{row.vehicle_number}_{row.activity}{clock_digits(row.start_seconds)}"


def _upsert(connection, model: type[Base], rows: list[dict], key: str) -> None:
    if not rows:
        return

    statement = upsert(model)
    columns = [column.name for column in model.__table__.columns if column.name != key]
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[key], set_={column: statement.excluded[column] for column in columns}
        ),
        rows,
    )


def _typed(model: type[Base], row: dict[str, str]) -> dict:
    """A feed file's row as the model's columns: empty text as NULL, numbers as numbers."""
    typed = {}
    for column in model.__table__.columns:
        value = row.get(column.name, "")
        python_type = column.type.python_type
        if value == "":
            typed[column.name] = None if column.nullable else value
        elif python_type is int:
            typed[column.name] = int(value)
        elif python_type is decimal.Decimal:
            typed[column.name] = decimal.Decimal(value)
        else:
            typed[column.name] = value

    return typed


def _integer(value: str) -> int | None:
    return int(value) if value else None


def _decimal(value: float, places: int) -> decimal.Decimal:
    return decimal.Decimal(f"{value:.{places}f}")
