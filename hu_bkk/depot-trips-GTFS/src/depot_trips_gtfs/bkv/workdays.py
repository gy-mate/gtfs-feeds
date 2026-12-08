"""BKV's working days, as the person answering FOI requests sees them: Hungary's working days, less the leave they
probably take.

The leave is worked out from each year's holidays alone, with no table per year:
- always the working days of the Monday–Friday week Christmas Eve falls in, those from Dec 27 to New Year's Eve, and
  those after Jan 1 in its own Monday–Friday week;
- and about SPREAD_LEAVE_DAYS more, in the short gaps between holidays that make the longest breaks for the fewest
  days, at least LEAVE_SPACING apart.
"""

import datetime
from functools import cache

import holidays

ONE_DAY = datetime.timedelta(days=1)

SPREAD_LEAVE_DAYS = 5
LONGEST_LEAVE_GAP = 4
LEAVE_SPACING = datetime.timedelta(days=30)


@cache
def public_days_off(year: int) -> frozenset[datetime.date]:
    """Hungary's public holidays and moved rest days in the year."""
    return frozenset(holidays.country_holidays("HU", years=year))


def is_off_by_law(day: datetime.date) -> bool:
    return day.weekday() >= 5 or day in public_days_off(day.year)


def is_working_day(day: datetime.date) -> bool:
    return not is_off_by_law(day) and day not in leave_days(day.year)


def working_day_before(day: datetime.date, count: int) -> datetime.date:
    """The count-th working day before the day, not counting the day itself."""
    return _nth_working_day(day, count, -ONE_DAY)


def working_day_after(day: datetime.date, count: int) -> datetime.date:
    """The count-th working day after the day, not counting the day itself."""
    return _nth_working_day(day, count, ONE_DAY)


@cache
def leave_days(year: int) -> frozenset[datetime.date]:
    taken = _year_end_leave(year)
    spread: list[datetime.date] = []

    for gap, days_off_before, days_off_after in _gaps_by_value(year):
        room = SPREAD_LEAVE_DAYS - len(spread)
        if room == 0:
            break

        if any(abs(day - leave) < LEAVE_SPACING for day in gap for leave in [*taken, *spread]):
            continue

        if len(gap) > room:
            gap = gap[:room] if days_off_before >= days_off_after else gap[-room:]

        spread.extend(gap)

    return frozenset([*taken, *spread])


def _nth_working_day(day: datetime.date, count: int, step: datetime.timedelta) -> datetime.date:
    found = 0
    while found < count:
        day += step
        if is_working_day(day):
            found += 1

    return day


def _year_end_leave(year: int) -> list[datetime.date]:
    christmas_eve = datetime.date(year, 12, 24)
    christmas_week = _weekdays_of_week(christmas_eve)
    between_the_holidays = [datetime.date(year, 12, number) for number in range(27, 32)]
    new_year = datetime.date(year, 1, 1)
    after_new_year = [day for day in _weekdays_of_week(new_year) if day > new_year]

    return [day for day in [*after_new_year, *christmas_week, *between_the_holidays] if not is_off_by_law(day)]


def _weekdays_of_week(day: datetime.date) -> list[datetime.date]:
    monday = day - day.weekday() * ONE_DAY

    return [monday + offset * ONE_DAY for offset in range(5)]


def _gaps_by_value(year: int) -> list[tuple[list[datetime.date], int, int]]:
    """The year's runs of at most LONGEST_LEAVE_GAP working days between two days off, each with the days off just
    before and after it; the ones that make the longest break per day of leave first."""
    gaps = []
    day = datetime.date(year, 1, 1)

    while day.year == year:
        if is_off_by_law(day) or not is_off_by_law(day - ONE_DAY):
            day += ONE_DAY
            continue

        gap = [day]
        while not is_off_by_law(gap[-1] + ONE_DAY):
            gap.append(gap[-1] + ONE_DAY)

        if len(gap) <= LONGEST_LEAVE_GAP:
            gaps.append((gap, _days_off_from(day - ONE_DAY, -ONE_DAY), _days_off_from(gap[-1] + ONE_DAY, ONE_DAY)))

        day = gap[-1] + ONE_DAY

    def value(gap_with_breaks: tuple[list[datetime.date], int, int]) -> tuple[float, int, datetime.date]:
        gap, days_off_before, days_off_after = gap_with_breaks
        days_off = days_off_before + days_off_after

        return -(days_off + len(gap)) / len(gap), -days_off, gap[0]

    return sorted(gaps, key=value)


def _days_off_from(day: datetime.date, step: datetime.timedelta) -> int:
    count = 0
    while is_off_by_law(day):
        count += 1
        day += step

    return count
