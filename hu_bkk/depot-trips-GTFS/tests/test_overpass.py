import datetime
import logging
import traceback
import urllib.parse

import httpx
import pytest

from depot_trips_gtfs import overpass

KEY = "secret/key"
HOSTS = ["first.example", "second.example", "keyed.example"]
AS_OF = datetime.datetime(2026, 12, 7, 2, 20, tzinfo=datetime.UTC)
NODE = {"type": "node", "id": 1, "lat": 47.1, "lon": 19.1}


def _answer(elements: list[dict] | None = None, data_from: str = "2026-12-31T00:00:00Z", **more: str) -> httpx.Response:
    found = [NODE] if elements is None else elements

    return httpx.Response(200, json={"osm3s": {"timestamp_osm_base": data_from}, "elements": found, **more})


UNUSABLE = {
    "refused": httpx.Response(504),
    "key refused": httpx.Response(401, json={"error": "invalid_key"}),
    "too many requests": httpx.Response(429),
    "too slow": httpx.ReadTimeout("no answer"),
    "out of reach": httpx.ConnectError("no such host"),
    "a web page": httpx.Response(200, text="<html>Maintenance</html>"),
    "other JSON": httpx.Response(200, json=["maintenance"]),
    "given up halfway": _answer(remark="runtime error: Query timed out"),
    "older than the date": _answer(data_from="2026-12-01T00:00:00Z"),
    "nothing found": _answer([]),
}


class Servers:
    """Stands in for the servers: answers as told, and keeps what it was asked and the waits between the rounds."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.answers: dict[str, httpx.Response | httpx.HTTPError] = {}
        self.asked: list[str] = []
        self.urls: list[str] = []
        self.queries: list[str] = []
        self.waits: list[float] = []
        monkeypatch.setattr(overpass.httpx, "post", self._post)
        monkeypatch.setattr(overpass.time, "sleep", self.waits.append)
        monkeypatch.setenv("FAIRWAYMAPPER_API_KEY", KEY)
        monkeypatch.setenv(
            "OVERPASS_URLS",
            "https://first.example/api/ https://second.example/overpass https://keyed.example/k/{key}/api/",
        )

    def _post(self, url: str, data: dict[str, str], **_: object) -> httpx.Response:
        host = urllib.parse.urlsplit(url).hostname or ""
        self.asked.append(host)
        self.urls.append(url)
        self.queries.append(data["data"])
        answer = self.answers[host]
        if isinstance(answer, httpx.HTTPError):
            raise answer

        return answer


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Servers:
    return Servers(monkeypatch)


def test_the_first_server_that_answers_is_the_last_one_asked(servers: Servers) -> None:
    servers.answers = {"first.example": _answer()}

    assert overpass.ask("node(1);out;", AS_OF) == [NODE]
    assert servers.urls == ["https://first.example/api/interpreter"]
    assert servers.queries == ['[out:json][timeout:50][date:"2026-12-07T02:20:00Z"];node(1);out;']


def test_without_a_date_osm_is_read_as_it_is_now(servers: Servers) -> None:
    servers.answers = {"first.example": _answer(data_from="2026-12-01T00:00:00Z")}

    assert overpass.ask("node(1);out;") == [NODE]
    assert servers.queries == ["[out:json][timeout:50];node(1);out;"]


@pytest.mark.parametrize("unusable", UNUSABLE.values(), ids=UNUSABLE.keys())
def test_the_next_server_is_asked_when_one_gives_no_usable_answer(
    servers: Servers, unusable: httpx.Response | httpx.HTTPError
) -> None:
    servers.answers = {"first.example": unusable, "second.example": _answer()}

    assert overpass.ask("node(1);out;", AS_OF) == [NODE]
    assert servers.asked == HOSTS[:2]
    assert servers.waits == []


def test_a_server_a_few_minutes_behind_the_date_still_counts(servers: Servers) -> None:
    servers.answers = {"first.example": _answer(data_from="2026-12-07T02:10:00Z")}

    assert overpass.ask("node(1);out;", AS_OF) == [NODE]


def test_all_servers_are_asked_again_after_a_wait(servers: Servers, monkeypatch: pytest.MonkeyPatch) -> None:
    servers.answers = dict.fromkeys(HOSTS, UNUSABLE["refused"])

    def recover(seconds: float) -> None:
        servers.waits.append(seconds)
        servers.answers["second.example"] = _answer()

    monkeypatch.setattr(overpass.time, "sleep", recover)

    assert overpass.ask("node(1);out;", AS_OF) == [NODE]
    assert servers.asked == [*HOSTS, *HOSTS[:2]]
    assert servers.waits == [30]


def test_after_the_last_round_it_fails_naming_each_servers_reason(servers: Servers) -> None:
    servers.answers = {
        "first.example": UNUSABLE["refused"],
        "second.example": UNUSABLE["too slow"],
        "keyed.example": UNUSABLE["nothing found"],
    }

    with pytest.raises(overpass.OverpassError) as raised:
        overpass.ask("node(1);out;", AS_OF)

    assert str(raised.value) == (
        "No Overpass server answered: first.example (HTTP 504), second.example (ReadTimeout), "
        "keyed.example (it found nothing)."
    )
    assert servers.asked == HOSTS * 3
    assert servers.waits == [30, 120]


def test_the_key_is_sent_but_never_logged_or_raised(servers: Servers, caplog: pytest.LogCaptureFixture) -> None:
    escaped = urllib.parse.quote(KEY, safe="")
    telling = httpx.ConnectError(f"can't reach https://keyed.example/k/{escaped}/api/interpreter")
    servers.answers = dict.fromkeys(HOSTS, telling)

    with caplog.at_level(logging.DEBUG), pytest.raises(overpass.OverpassError) as raised:
        overpass.ask("node(1);out;", AS_OF)

    assert f"https://keyed.example/k/{escaped}/api/interpreter" in servers.urls
    told = caplog.text + "".join(traceback.format_exception(raised.value))
    assert "keyed.example" in told
    assert KEY not in told and escaped not in told


def test_a_server_needing_the_key_is_left_out_without_one(servers: Servers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAIRWAYMAPPER_API_KEY", "")
    servers.answers = dict.fromkeys(HOSTS, UNUSABLE["refused"])

    with pytest.raises(overpass.OverpassError):
        overpass.ask("node(1);out;", AS_OF)

    assert servers.asked == HOSTS[:2] * 3


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


def test_the_key_is_used_with_one_request_to_its_server_only(
    servers: Servers, caplog: pytest.LogCaptureFixture
) -> None:
    servers.answers = {"keyed.example": _answer([{"type": "relation", "id": 37244}])}

    overpass.use_key()

    assert servers.asked == ["keyed.example"]
    assert _errors(caplog) == []


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_is_an_error_at_once_and_isnt_named(
    servers: Servers, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    servers.answers = {"keyed.example": httpx.Response(status, json={"error": "invalid_key"})}

    overpass.use_key()

    assert servers.asked == ["keyed.example"]
    [error] = _errors(caplog)
    assert "keyed.example" in error and f"HTTP {status}" in error
    assert KEY not in caplog.text and urllib.parse.quote(KEY, safe="") not in caplog.text


def test_a_keyed_server_that_is_down_is_tried_again_and_is_no_error(
    servers: Servers, caplog: pytest.LogCaptureFixture
) -> None:
    servers.answers = {"keyed.example": UNUSABLE["refused"]}

    overpass.use_key()

    assert servers.asked == ["keyed.example"] * 3
    assert servers.waits == [30, 120]
    assert _errors(caplog) == []


def test_without_a_key_there_is_nothing_to_use(servers: Servers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAIRWAYMAPPER_API_KEY", "")

    overpass.use_key()

    assert servers.asked == []


def test_the_example_settings_name_the_servers_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAIRWAYMAPPER_API_KEY", "k")

    assert overpass._servers() == [
        ("maps.vk.com", "https://maps.vk.com/osm/tools/overpass/api/interpreter"),
        ("overpass-api.de", "https://overpass-api.de/api/interpreter"),
        ("overpass.private.coffee", "https://overpass.private.coffee/api/interpreter"),
        ("api.fairwaymapper.com", "https://api.fairwaymapper.com/k/k/api/interpreter"),
    ]
