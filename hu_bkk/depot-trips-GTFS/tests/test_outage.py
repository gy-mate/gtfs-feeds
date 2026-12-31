import logging
import sys

import httpx
import pytest

from depot_trips_gtfs import cli, storage
from depot_trips_gtfs.bkv.foi import current_coverage
from depot_trips_gtfs.outage import FeedDownError, reading_bkk_schedule_feed
from depot_trips_gtfs.overpass import OverpassError

REQUEST = httpx.Request("GET", "https://go.example/budapest_gtfs.zip?key=secret")
BKK_DOWN = FeedDownError("No BKK Schedule feed", "BKK's Schedule feed can't be read (HTTP 503).")


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (httpx.HTTPStatusError("503 for …?key=secret", request=REQUEST, response=httpx.Response(503)), "HTTP 503"),
        (httpx.ReadTimeout("secret"), "ReadTimeout"),
    ],
)
def test_bkks_schedule_feed_being_down_says_why_without_its_address(error: httpx.HTTPError, problem: str) -> None:
    with pytest.raises(FeedDownError) as raised, reading_bkk_schedule_feed():
        raise error

    assert str(raised.value) == f"BKK's Schedule feed can't be read ({problem})."


def test_the_foi_run_reports_bkks_schedule_feed_being_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def read(*_: str) -> bytes:
        raise httpx.ConnectError("no such host")

    monkeypatch.setattr(storage, "read_zip_member_http", read)

    with pytest.raises(FeedDownError, match="ConnectError"):
        current_coverage(None)


@pytest.mark.parametrize(
    ("command", "outage", "subject", "meaning"),
    [
        ("build", BKK_DOWN, "No BKK Schedule feed: build stopped", "the published zip stays as it is"),
        ("foi", BKK_DOWN, "No BKK Schedule feed: FOI stopped", "a request to BKV that is due isn't sent for now"),
        (
            "build",
            OverpassError({"first.example": "HTTP 504"}),
            "No Overpass server: build stopped",
            "the published zip stays as it is",
        ),
    ],
)
def test_a_command_stopped_by_a_feed_being_down_says_what_it_means_without_a_traceback(
    command: str,
    outage: FeedDownError,
    subject: str,
    meaning: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def run(_: object) -> None:
        raise outage

    monkeypatch.setattr(cli, "_run", run)
    monkeypatch.setattr(sys, "argv", ["depot-trips-gtfs", "BKV", command])

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    [error] = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert stopped.value.code == 1
    assert vars(error)["mail_subject"] == subject and len(f"Re: {subject}") <= 40
    assert error.getMessage().startswith(str(outage)) and meaning in error.getMessage()
    assert error.exc_info is None
