import asyncio
import datetime
import logging
import time
from zoneinfo import ZoneInfo

import httpx
import pytest
from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs.realtime import server
from depot_trips_gtfs.realtime.predict import IndexChain, NextTrip, PassedStop
from depot_trips_gtfs.realtime.server import STALE_AFTER_SECONDS, FeedState, RealtimeConfig


class Source:
    def __init__(self) -> None:
        self.current_version = "1"
        self.loads: list[tuple[datetime.date, datetime.date]] = []
        self.fails = False

    def version(self) -> str:
        if self.fails:
            raise ConnectionError("the database is down")

        return self.current_version

    def chains(self, first: datetime.date, last: datetime.date) -> list[IndexChain]:
        self.loads.append((first, last))

        return []

    def next_trips(self, first: datetime.date, last: datetime.date) -> dict[datetime.date, list[NextTrip]]:
        return {first: [NextTrip("ARRIVING", "NEXT", 7 * 3600)]}


def state_of(source: Source) -> FeedState:
    return FeedState(RealtimeConfig("http://tu", "http://vp", source, ("/feed",), "Europe/Budapest"))


def test_the_chains_are_loaded_again_only_when_they_change() -> None:
    source = Source()
    state = state_of(source)

    state._reload_index_if_changed()
    state._reload_index_if_changed()
    source.current_version = "2"
    state._reload_index_if_changed()

    assert len(source.loads) == 2
    first, last = source.loads[0]
    assert (last - first).days == 2


def test_the_loaded_chains_stay_while_the_source_cant_be_read() -> None:
    source = Source()
    state = state_of(source)
    state._reload_index_if_changed()
    predictor = state.predictor

    source.fails = True
    state._reload_index_if_changed()

    assert state.predictor is predictor


def test_without_chains_a_failing_source_is_an_error() -> None:
    source = Source()
    source.fails = True

    with pytest.raises(ConnectionError):
        state_of(source)._reload_index_if_changed()


class Store:
    def __init__(self, stored: dict, last_stops: dict | None = None) -> None:
        self.stored = stored
        self.last_stops = last_stops or {}
        self.recorded: list[PassedStop] = []

    def load(self, first: datetime.date, last: datetime.date) -> dict:
        return self.stored

    def used_last_stops(self, first: datetime.date, last: datetime.date) -> dict:
        return self.last_stops

    def shown_last_stops(self, first: datetime.date, last: datetime.date) -> dict:
        return self.last_stops

    def record(self, stops) -> None:
        self.recorded += stops


def test_passed_stops_from_the_store_join_those_measured_here_whose_times_stand() -> None:
    # The server keeps only yesterday's and today's passed stops.
    day = datetime.datetime.now(ZoneInfo("Europe/Budapest")).date()
    store = Store({(day, "RUN"): {0: 100, 1: 200}})
    state = FeedState(
        RealtimeConfig("http://tu", "http://vp", Source(), ("/feed",), "Europe/Budapest", passed_stops=store)
    )
    state.passed = {(day, "RUN"): {1: 150, 2: 300}}

    state._reload_index_if_changed()
    state._keep_passed_stops([PassedStop(day, "RUN", 2, 300)])

    assert state.passed == {(day, "RUN"): {0: 100, 1: 150, 2: 300}}
    assert store.recorded == [PassedStop(day, "RUN", 2, 300)]


def test_last_stops_from_the_store_join_those_seen_here_and_old_days_go() -> None:
    day = datetime.datetime.now(ZoneInfo("Europe/Budapest")).date()
    store = Store({}, {(day, "STORED"): "F00568", (day, "BOTH"): "082201"})
    state = FeedState(
        RealtimeConfig("http://tu", "http://vp", Source(), ("/feed",), "Europe/Budapest", passed_stops=store)
    )
    seen_here = {(day, "BOTH"): "F00568", (day - datetime.timedelta(days=2), "OLD"): "F00568"}
    state.used_last_stops, state.shown_last_stops = dict(seen_here), dict(seen_here)

    state._reload_index_if_changed()

    joined = {(day, "STORED"): "F00568", (day, "BOTH"): "F00568"}
    assert state.used_last_stops == joined
    assert state.shown_last_stops == joined


def feeds(failing: set[str]) -> httpx.AsyncClient:
    """Reads BKK's feeds, of which those named in `failing` answer HTTP 500."""
    empty_feed = gtfs_realtime_pb2.FeedMessage()
    empty_feed.header.gtfs_realtime_version = "2.0"

    def handle(request: httpx.Request) -> httpx.Response:
        source = request.url.host
        if source in failing:
            return httpx.Response(500)
        if source == "futar":
            return httpx.Response(200, json={"status": "OK", "data": {"list": []}})

        return httpx.Response(200, content=empty_feed.SerializeToString())

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def state_with_futar() -> FeedState:
    config = RealtimeConfig(
        "http://tu/?key=secret",
        "http://vp/?key=secret",
        Source(),
        ("/feed",),
        "Europe/Budapest",
        futar_vehicles_url="http://futar/",
        futar_key="secret",
    )

    return FeedState(config)


class StopRefreshing(Exception):
    """Ends refresh_forever after one round."""


def refresh_once(state: FeedState, monkeypatch: pytest.MonkeyPatch, failing: set[str]) -> None:
    async def stop(_: float) -> None:
        raise StopRefreshing

    with monkeypatch.context() as patched:
        client = feeds(failing)
        patched.setattr(server.httpx, "AsyncClient", lambda **_: client)
        patched.setattr(server.asyncio, "sleep", stop)

        with pytest.raises(StopRefreshing):
            asyncio.run(state.refresh_forever())


def errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize(("down", "feed"), [("vp", "VehiclePositions"), ("futar", "Futár")])
def test_one_position_source_down_doesnt_stop_the_refresh(
    down: str, feed: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = state_with_futar()

    refresh_once(state, monkeypatch, {down})

    assert state.updated
    assert state.problems == {feed: "HTTP 500"}
    assert errors(caplog) == []


@pytest.mark.parametrize(
    ("failing", "subject", "feeds_down"),
    [
        ({"tu"}, "No BKK TripUpdates", "TripUpdates (HTTP 500)"),
        (
            {"vp", "futar"},
            "No BKK VehiclePositions & Futár",
            "VehiclePositions (HTTP 500) and Futár (HTTP 500)",
        ),
        ({"tu", "futar"}, "No BKK TripUpdates & Futár", "TripUpdates (HTTP 500) and Futár (HTTP 500)"),
        (
            {"tu", "vp"},
            "No BKK TripUpdates & VehiclePositions",
            "TripUpdates (HTTP 500) and VehiclePositions (HTTP 500)",
        ),
        (
            {"tu", "vp", "futar"},
            "All BKK realtime feeds down",
            "TripUpdates (HTTP 500), VehiclePositions (HTTP 500) and Futár (HTTP 500)",
        ),
    ],
)
def test_an_outage_that_takes_our_feed_offline_names_the_feeds_and_what_it_means(
    failing: set[str],
    subject: str,
    feeds_down: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = state_with_futar()
    state.updated = time.monotonic() - STALE_AFTER_SECONDS - 1
    state.updated_at = datetime.datetime(2026, 12, 31, 9, 56, 1, tzinfo=ZoneInfo("Europe/Budapest"))

    refresh_once(state, monkeypatch, failing)

    [error] = errors(caplog)
    back = "feed is" if len(failing) == 1 else "feeds are"
    assert vars(error)["mail_subject"] == subject and len(subject) <= 40
    assert error.getMessage() == (
        f"BKK's {feeds_down} can't be read. Without them, the depot trips have no realtime updates: our TripUpdates "
        f"were last made at 09:56:01, and answer HTTP 503 until BKK's {back} back."
    )
    assert error.exc_info is None
    assert "secret" not in caplog.text


def test_a_short_outage_is_only_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    state = state_with_futar()
    refresh_once(state, monkeypatch, set())

    refresh_once(state, monkeypatch, {"tu"})

    assert errors(caplog) == []
    assert "TripUpdates can't be read (HTTP 500)" in caplog.text


def test_an_app_started_during_an_outage_says_so_after_a_minute(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = state_with_futar()
    refresh_once(state, monkeypatch, {"tu"})
    assert errors(caplog) == []

    state.started -= STALE_AFTER_SECONDS + 1
    refresh_once(state, monkeypatch, {"tu"})

    [error] = errors(caplog)
    assert f"haven't been made since the app started at {state.started_at:%H:%M:%S}" in error.getMessage()


def test_an_outage_is_one_error_whichever_feeds_go_down_during_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = state_with_futar()
    state.started -= STALE_AFTER_SECONDS + 1

    refresh_once(state, monkeypatch, {"tu"})
    refresh_once(state, monkeypatch, {"vp", "futar"})

    assert len({vars(error)["error_kind"] for error in errors(caplog)}) == 1


def test_an_unexpected_error_keeps_its_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = state_with_futar()
    monkeypatch.setattr(server, "read_operator_feeds", lambda *_: 1 / 0)

    refresh_once(state, monkeypatch, set())

    [error] = errors(caplog)
    assert error.exc_info and error.exc_info[0] is ZeroDivisionError
