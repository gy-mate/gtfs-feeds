"""Streams a GTFS Schedule zip, indexes its trams, and writes new feeds."""

import csv
import datetime
import io
import math
import zipfile
from array import array
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

TRAM_ROUTE_TYPE = "0"


@dataclass(frozen=True)
class Stop:
    stop_id: str
    name: str
    lat: float
    lon: float


@dataclass(frozen=True)
class Trip:
    trip_id: str
    route_id: str
    service_id: str
    block_id: str
    shape_id: str
    wheelchair_accessible: str
    bikes_allowed: str

    @property
    def block_parts(self) -> tuple[str, str, str, int] | None:
        """BKK's block_id is <timetable>_<line>_<Forg. szám>_<sequence>; the line may differ from route_id."""
        parts = self.block_id.split("_")
        if len(parts) != 4 or not parts[3].isdigit():
            return None

        return parts[0], parts[1], parts[2], int(parts[3])


@dataclass
class TripStops:
    """One tram trip's stops in order, with times in seconds past the service day's midnight and the distance
    travelled along its shape (NaN where the feed gives none)."""

    stop_ids: tuple[str, ...]
    arrivals: array
    departures: array
    distances: array


@dataclass(frozen=True)
class ShapePoint:
    lat: float
    lon: float
    distance: float


@dataclass
class TramFeed:
    stops: dict[str, Stop]
    routes: dict[str, str]
    trips: dict[str, Trip]
    trip_stops: dict[str, TripStops]
    service_dates: dict[str, set[datetime.date]]
    stop_ids_by_name: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        by_name = defaultdict(list)
        for stop in self.stops.values():
            by_name[stop.name].append(stop.stop_id)

        self.stop_ids_by_name = dict(by_name)


class GtfsArchive:
    def __init__(self, path: Path) -> None:
        self.path = path

    def names(self) -> list[str]:
        with zipfile.ZipFile(self.path) as archive:
            return archive.namelist()

    def rows(self, name: str) -> Iterator[dict[str, str]]:
        with zipfile.ZipFile(self.path) as archive, archive.open(name) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
            yield from csv.DictReader(text)

    def header(self, name: str) -> list[str]:
        with zipfile.ZipFile(self.path) as archive, archive.open(name) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")

            return next(csv.reader(text))

    def load_tram_feed(self) -> TramFeed:
        stops = {
            row["stop_id"]: Stop(row["stop_id"], row["stop_name"], float(row["stop_lat"]), float(row["stop_lon"]))
            for row in self.rows("stops.txt")
            if row["stop_lat"] and row["stop_lon"]
        }
        routes = {row["route_id"]: row["route_short_name"] for row in self.rows("routes.txt")}
        tram_routes = {row["route_id"] for row in self.rows("routes.txt") if row["route_type"] == TRAM_ROUTE_TYPE}

        trips = {
            row["trip_id"]: Trip(
                trip_id=row["trip_id"],
                route_id=row["route_id"],
                service_id=row["service_id"],
                block_id=row.get("block_id", ""),
                shape_id=row.get("shape_id", ""),
                wheelchair_accessible=row.get("wheelchair_accessible", ""),
                bikes_allowed=row.get("bikes_allowed", ""),
            )
            for row in self.rows("trips.txt")
            if row["route_id"] in tram_routes
        }

        return TramFeed(
            stops=stops,
            routes=routes,
            trips=trips,
            trip_stops=self._trip_stops(trips),
            service_dates=self.service_dates(),
        )

    def service_dates(self) -> dict[str, set[datetime.date]]:
        dates = defaultdict(set)
        names = self.names()

        if "calendar.txt" in names:
            weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
            for row in self.rows("calendar.txt"):
                day, last = parse_date(row["start_date"]), parse_date(row["end_date"])
                while day <= last:
                    if row[weekdays[day.weekday()]] == "1":
                        dates[row["service_id"]].add(day)
                    day += datetime.timedelta(days=1)

        if "calendar_dates.txt" in names:
            for row in self.rows("calendar_dates.txt"):
                day = parse_date(row["date"])
                if row["exception_type"] == "1":
                    dates[row["service_id"]].add(day)
                else:
                    dates[row["service_id"]].discard(day)

        return dict(dates)

    def coverage(self) -> tuple[datetime.date, datetime.date]:
        """The first and last day the feed covers: feed_info.txt's dates, else its first and last service day."""
        if "feed_info.txt" in self.names():
            feed_info = next(self.rows("feed_info.txt"), {})
            start, end = feed_info.get("feed_start_date"), feed_info.get("feed_end_date")
            if start and end:
                return parse_date(start), parse_date(end)

        days = [day for service_days in self.service_dates().values() for day in service_days]

        return min(days), max(days)

    def shapes(self, shape_ids: set[str]) -> dict[str, list[ShapePoint]]:
        points_by_shape = defaultdict(list)
        for row in self.rows("shapes.txt"):
            if row["shape_id"] in shape_ids:
                distance = float(row["shape_dist_traveled"]) if row.get("shape_dist_traveled") else math.nan
                points_by_shape[row["shape_id"]].append(
                    (
                        int(row["shape_pt_sequence"]),
                        ShapePoint(float(row["shape_pt_lat"]), float(row["shape_pt_lon"]), distance),
                    )
                )

        return {shape_id: [point for _, point in sorted(points)] for shape_id, points in points_by_shape.items()}

    def _trip_stops(self, trips: dict[str, Trip]) -> dict[str, TripStops]:
        rows_by_trip = defaultdict(list)
        for row in self.rows("stop_times.txt"):
            if row["trip_id"] in trips:
                distance = row.get("shape_dist_traveled", "")
                rows_by_trip[row["trip_id"]].append(
                    (
                        int(row["stop_sequence"]),
                        row["stop_id"],
                        parse_clock(row["arrival_time"]),
                        parse_clock(row["departure_time"]),
                        float(distance) if distance else math.nan,
                    )
                )

        # Many trips share a stop pattern; keep one tuple of each.
        patterns: dict[tuple[str, ...], tuple[str, ...]] = {}
        trip_stops = {}
        for trip_id, rows in rows_by_trip.items():
            rows.sort()
            stop_ids = tuple(row[1] for row in rows)
            trip_stops[trip_id] = TripStops(
                stop_ids=patterns.setdefault(stop_ids, stop_ids),
                arrivals=array("i", (row[2] for row in rows)),
                departures=array("i", (row[3] for row in rows)),
                distances=array("d", (row[4] for row in rows)),
            )

        return trip_stops


def write_feed(target: Path, files: Mapping[str, tuple[list[str], Iterable[dict[str, str]]]]) -> None:
    """Write a GTFS zip of `files`: name → (header, rows); a row's missing columns are left empty."""
    temporary = target.with_name(target.name + ".partial")

    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, (header, rows) in files.items():
            with archive.open(name, "w", force_zip64=True) as raw:
                text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
                writer = csv.DictWriter(text, fieldnames=header, lineterminator="\n", restval="", extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
                text.flush()
                text.detach()

    temporary.replace(target)


def parse_date(value: str) -> datetime.date:
    return datetime.date(int(value[:4]), int(value[4:6]), int(value[6:8]))


def parse_clock(value: str) -> int:
    hours, minutes, seconds = (int(part) for part in value.strip().split(":"))

    return hours * 3600 + minutes * 60 + seconds


def format_clock(seconds: int) -> str:
    """GTFS time, which keeps counting past 24:00 on the same service day."""
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{hours:02}:{minutes:02}:{seconds:02}"
