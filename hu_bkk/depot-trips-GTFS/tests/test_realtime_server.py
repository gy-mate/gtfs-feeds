import datetime

import pytest

from depot_trips_gtfs.realtime.predict import IndexChain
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
