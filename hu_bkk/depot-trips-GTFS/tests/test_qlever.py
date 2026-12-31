import httpx
import pytest

from depot_trips_gtfs import shapes

ANSWER = httpx.Response(200, json={"results": {"bindings": []}})
BUSY = httpx.Response(429)
DOWN = httpx.Response(503)
BAD_QUERY = httpx.Response(400)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds waited between the tries, without waiting them."""
    waited: list[float] = []
    monkeypatch.setattr(shapes.time, "sleep", waited.append)

    return waited


def _answers(monkeypatch: pytest.MonkeyPatch, *outcomes: httpx.Response | httpx.HTTPError) -> None:
    left = iter(outcomes)

    def post(url: str, **_: object) -> httpx.Response:
        outcome = next(left)
        if isinstance(outcome, httpx.HTTPError):
            raise outcome

        outcome.request = httpx.Request("POST", url)

        return outcome

    monkeypatch.setattr(shapes.httpx, "post", post)


def test_qlever_is_asked_again_while_busy_or_out_of_reach(monkeypatch: pytest.MonkeyPatch, waits: list[float]) -> None:
    _answers(monkeypatch, BUSY, DOWN, httpx.ReadTimeout("too slow"), ANSWER)

    assert shapes._ask_qlever("SELECT") is ANSWER
    assert waits == list(shapes.QLEVER_RETRY_SECONDS[:3])


def test_a_query_qlever_rejects_is_not_asked_again(monkeypatch: pytest.MonkeyPatch, waits: list[float]) -> None:
    _answers(monkeypatch, BAD_QUERY)

    with pytest.raises(httpx.HTTPStatusError):
        shapes._ask_qlever("SELECT")

    assert waits == []


def test_the_last_refusal_is_raised(monkeypatch: pytest.MonkeyPatch, waits: list[float]) -> None:
    _answers(monkeypatch, *[BUSY] * (len(shapes.QLEVER_RETRY_SECONDS) + 1))

    with pytest.raises(httpx.HTTPStatusError):
        shapes._ask_qlever("SELECT")

    assert waits == list(shapes.QLEVER_RETRY_SECONDS)
