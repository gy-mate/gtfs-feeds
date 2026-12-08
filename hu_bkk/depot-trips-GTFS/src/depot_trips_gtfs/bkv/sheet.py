"""Reads BKV's "Kocsiszíni menetek" workbook: the pull-out (GF) and pull-in (FG) runs of one reference day."""

import datetime
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import openpyxl

type Activity = Literal["GF", "FG"]

# Runs starting before this belong to the previous service day, as GTFS writes them: 00:13 is 24:13.
SERVICE_DAY_START_SECONDS = 3 * 3600

REFERENCE_DATE_PATTERN = re.compile(r"Referencia nap dátuma:\s*(\d{4})\.(\d{2})\.(\d{2})")
HEADER_FIRST_CELL = "Visz."


@dataclass(frozen=True)
class SheetRow:
    activity: Activity
    route_id: str
    timetable_type: str
    day_type: str
    vehicle_number: str
    start_seconds: int
    end_seconds: int
    from_code: str
    from_name: str
    to_code: str
    to_name: str
    carries_passengers: bool
    # Columns the sheets have since December 2026; None in older ones.
    # MR száma: the timetable, which BKK's service_ids start with, e.g. D21718.
    timetable_number: str | None = None
    # Tev. visz. and Tev. forgsz.: the line and vehicle number the run is performed as, e.g. line 4's vehicle as 6.
    run_route_id: str | None = None
    run_vehicle_number: str | None = None
    # Útv. vez. and Útv. hossz: BKV's code of the route the run takes, and its length in metres.
    routing_code: str | None = None
    route_metres: int | None = None

    @property
    def variant(self) -> str:
        """The service variant BKK's service_ids carry after their numeric prefix, e.g. K1HP."""
        return self.timetable_type + self.day_type

    @property
    def published_route_id(self) -> str:
        """The line the run is performed as, where the sheet says, else its own line."""
        return self.run_route_id or self.route_id


@dataclass
class Chain:
    """Consecutive runs of one vehicle, each starting where and when the previous one ended."""

    activity: Activity
    route_id: str
    vehicle_number: str
    rows: list[SheetRow] = field(default_factory=list)

    @property
    def carries_passengers(self) -> bool:
        return any(row.carries_passengers for row in self.rows)

    @property
    def rows_for_predictions(self) -> list[SheetRow]:
        """The runs up to the last one with passengers: later ones never affect a published prediction."""
        last_with_passengers = max(i for i, row in enumerate(self.rows) if row.carries_passengers)

        return self.rows[: last_with_passengers + 1]


@dataclass(frozen=True)
class DepotSheet:
    reference_date: datetime.date
    rows: list[SheetRow]

    @property
    def chains(self) -> list[Chain]:
        return build_chains(self.rows)

    @property
    def chains_with_passengers(self) -> list[Chain]:
        return [chain for chain in self.chains if chain.carries_passengers]


def read_sheet(path: Path) -> DepotSheet:
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    reference_dates = set()
    rows = []

    for worksheet in workbook.worksheets:
        cells = [list(row) for row in worksheet.iter_rows(values_only=True)]
        reference_dates.add(_reference_date(cells))
        rows.extend(_runs(cells))

    workbook.close()

    if len(reference_dates) != 1:
        raise ValueError(f"The worksheets name different reference days: {sorted(reference_dates)}")

    return DepotSheet(reference_date=reference_dates.pop(), rows=rows)


def build_chains(rows: list[SheetRow]) -> list[Chain]:
    rows_by_vehicle = defaultdict(list)
    for row in rows:
        rows_by_vehicle[(row.activity, row.route_id, row.vehicle_number)].append(row)

    chains = []
    for (activity, route_id, vehicle_number), vehicle_rows in rows_by_vehicle.items():
        vehicle_rows.sort(key=lambda row: row.start_seconds)
        chain = Chain(activity, route_id, vehicle_number, [vehicle_rows[0]])

        for row in vehicle_rows[1:]:
            previous = chain.rows[-1]
            continues_previous = row.start_seconds == previous.end_seconds and (
                row.from_code == previous.to_code or row.from_name == previous.to_name
            )
            if continues_previous:
                chain.rows.append(row)
            else:
                chains.append(chain)
                chain = Chain(activity, route_id, vehicle_number, [row])

        chains.append(chain)

    return chains


def _reference_date(cells: Sequence[Sequence[object]]) -> datetime.date:
    for row in cells[:5]:
        for value in row:
            match = REFERENCE_DATE_PATTERN.search(str(value or ""))
            if match:
                year, month, day = (int(part) for part in match.groups())

                return datetime.date(year, month, day)

    raise ValueError("No 'Referencia nap dátuma' in the worksheet's header")


def _runs(cells: Sequence[Sequence[object]]) -> list[SheetRow]:
    header_index = next(i for i, row in enumerate(cells) if row and row[0] == HEADER_FIRST_CELL)
    header = [str(value or "").strip() for value in cells[header_index]]
    column = {name: header.index(name) for name in header if name}
    from_code_column, to_code_column = header.index("Kezdés helye"), header.index("Végzés helye")

    runs = []
    for row in cells[header_index + 1 :]:
        if not row:
            continue

        activity: Activity
        match row[column["Tev."]]:
            case "GF":
                activity = "GF"
            case "FG":
                activity = "FG"
            case _:
                continue

        start_seconds = _seconds_of_day(row[column["Kezd"]])
        end_seconds = _seconds_of_day(row[column["Végez"]])
        if start_seconds < SERVICE_DAY_START_SECONDS:
            start_seconds += 24 * 3600
        while end_seconds < start_seconds:
            end_seconds += 24 * 3600

        runs.append(
            SheetRow(
                activity=activity,
                route_id=str(row[column["Visz."]]).strip(),
                timetable_type=str(row[column["MR típ"]]).strip(),
                day_type=str(row[column["Nap-típ"]]).strip(),
                vehicle_number=str(row[column["Forg. szám"]]).strip(),
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                from_code=str(row[from_code_column]).strip(),
                from_name=str(row[from_code_column + 1]).strip(),
                to_code=str(row[to_code_column]).strip(),
                to_name=str(row[to_code_column + 1]).strip(),
                carries_passengers=row[column["Utas"]] == "I",
                timetable_number=_optional_text(row, column.get("MR száma")),
                run_route_id=_optional_text(row, column.get("Tev. visz.")),
                run_vehicle_number=_optional_text(row, column.get("Tev. forgsz.")),
                routing_code=_optional_text(row, column.get("Útv. vez.")),
                route_metres=_optional_metres(row, column.get("Útv. hossz")),
            )
        )

    return runs


def _optional_text(row: Sequence[object], index: int | None) -> str | None:
    if index is None or index >= len(row) or row[index] in (None, ""):
        return None

    return str(row[index]).strip() or None


def _optional_metres(row: Sequence[object], index: int | None) -> int | None:
    text = _optional_text(row, index)

    return round(float(text)) if text else None


def _seconds_of_day(value: object) -> int:
    if isinstance(value, datetime.time):
        return value.hour * 3600 + value.minute * 60 + value.second

    hours, minutes = str(value).strip().split(":")[:2]

    return int(hours) * 3600 + int(minutes) * 60
