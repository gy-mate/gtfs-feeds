import datetime

from depot_trips_gtfs.bkv.workdays import is_working_day, leave_days, working_day_after, working_day_before


def days(year: int, *month_days: tuple[int, int]) -> set[datetime.date]:
    return {datetime.date(year, month, day) for month, day in month_days}


def test_2026_leave_is_spread_around_easter_summer_and_the_year_end() -> None:
    assert leave_days(2026) == days(
        2026, (4, 1), (4, 2), (8, 17), (8, 18), (8, 19), (12, 21), (12, 22), (12, 23), (12, 28), (12, 29), (12, 30),
        (12, 31),
    )  # fmt: skip


def test_2027_leave_is_spread_around_easter_pentecost_and_the_year_end() -> None:
    assert leave_days(2027) == days(
        2027, (3, 22), (3, 23), (3, 24), (3, 25), (5, 18), (12, 20), (12, 21), (12, 22), (12, 23), (12, 27), (12, 28),
        (12, 29), (12, 30), (12, 31),
    )  # fmt: skip


def test_a_new_year_on_a_monday_takes_the_rest_of_its_week_off() -> None:
    assert days(2029, (1, 2), (1, 3), (1, 4), (1, 5)) <= leave_days(2029)


def test_moved_rest_days_and_leave_are_not_working_days() -> None:
    assert not is_working_day(datetime.date(2026, 8, 21))
    assert not is_working_day(datetime.date(2026, 12, 22))
    assert is_working_day(datetime.date(2026, 12, 10))


def test_working_days_are_counted_past_holidays_and_leave() -> None:
    assert working_day_before(datetime.date(2027, 1, 1), 10) == datetime.date(2026, 12, 7)
    assert working_day_after(datetime.date(2026, 12, 8), 2) == datetime.date(2026, 12, 10)
