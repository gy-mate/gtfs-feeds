import asyncio
import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from google.transit import gtfs_realtime_pb2

from depot_trips_gtfs.realtime.predict import IndexChain, PassedStop
from depot_trips_gtfs.realtime.server import FeedState, RealtimeConfig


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
    def __init__(self, stored: dict) -> None:
        self.stored = stored
        self.recorded: list[PassedStop] = []

    def load(self, first: datetime.date, last: datetime.date) -> dict:
        return self.stored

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


def refreshed(failing: set[str]) -> FeedState:
    """A state refreshed once against feeds of which those named in `failing` answer HTTP 500."""
    empty_feed = gtfs_realtime_pb2.FeedMessage()
    empty_feed.header.gtfs_realtime_version = "2.0"

    def handle(request: httpx.Request) -> httpx.Response:
        source = request.url.host
        if source in failing:
            return httpx.Response(500)
        if source == "futar":
            return httpx.Response(200, json={"status": "OK", "data": {"list": []}})

        return httpx.Response(200, content=empty_feed.SerializeToString())

    config = RealtimeConfig(
        "http://tu/",
        "http://vp/",
        Source(),
        ("/feed",),
        "Europe/Budapest",
        futar_vehicles_url="http://futar/",
        futar_key="k",
    )
    state = FeedState(config)

    async def refresh() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await state.refresh(client)

    asyncio.run(refresh())

    return state


@pytest.mark.parametrize("down", ["vp", "futar"])
def test_one_position_source_down_doesnt_stop_the_refresh(down: str) -> None:
    state = refreshed({down})

    assert state.updated
    assert state.sources_up == {"VehiclePositions": down != "vp", "Futár": down != "futar"}


def test_with_both_position_sources_down_the_refresh_fails() -> None:
    with pytest.raises(RuntimeError, match="Neither VehiclePositions nor Futár"):
        refreshed({"vp", "futar"})
