import datetime
import logging
import re
from email.message import EmailMessage
from pathlib import Path

from depot_trips_gtfs.mail import message_id_header
from depot_trips_gtfs.notify import (
    ErrorEvent,
    ErrorMail,
    ErrorReporter,
    MemoryEpisodeStore,
    _subject_from,
    failure_subject,
)

SOURCES = Path(__file__).parents[1] / "src" / "depot_trips_gtfs"
START = datetime.datetime(2026, 11, 16, 9, 0, tzinfo=datetime.UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime.datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += datetime.timedelta(**delta)


class Outbox:
    def __init__(self, failing: bool = False) -> None:
        self.sent: list[EmailMessage] = []
        self.failing = failing

    def __call__(self, message: EmailMessage) -> str:
        if self.failing:
            raise ConnectionError("SES is down")
        self.sent.append(message)

        return f"ses-{len(self.sent)}"


def reporter(command: str = "build") -> tuple[ErrorReporter, MemoryEpisodeStore, Outbox, Clock]:
    store, outbox, clock = MemoryEpisodeStore(), Outbox(), Clock()

    return ErrorReporter(command, store, outbox, "owner@example.com", clock), store, outbox, clock


def event(kind: str = "build | feed | Download failed") -> ErrorEvent:
    return ErrorEvent(kind=kind, subject="No feed", message="Download failed: 503", traceback="Traceback …")


def test_an_error_is_mailed_once_while_it_lasts() -> None:
    errors, store, outbox, clock = reporter()

    errors.report(event())
    clock.advance(minutes=5)
    errors.report(event())

    assert len(outbox.sent) == 1
    assert outbox.sent[0]["Subject"] == "No feed"
    assert outbox.sent[0].get_content().startswith("Download failed: 503\n\nCommand: build\n")
    assert outbox.sent[0]["To"] == "owner@example.com"
    assert store.episodes[0].occurrences == 2
    assert store.episodes[0].last_seen == START + datetime.timedelta(minutes=5)


def test_a_successful_run_resolves_what_it_did_not_log_again_with_a_reply() -> None:
    errors, store, outbox, clock = reporter()
    errors.report(event())
    errors.report(event("build | sheet | Unreadable"))

    next_run = ErrorReporter("build", store, outbox, "owner@example.com", clock)
    clock.advance(hours=1)
    next_run.report(event("build | sheet | Unreadable"))
    next_run.resolve_unseen()

    resolution = outbox.sent[-1]
    assert len(outbox.sent) == 3
    assert resolution["Subject"] == "Re: No feed"
    assert resolution["In-Reply-To"] == message_id_header("ses-1")
    assert resolution["References"] == message_id_header("ses-1")
    assert [episode.resolved_at is not None for episode in store.episodes] == [True, False]


def test_realtime_errors_resolve_after_an_hour_without_them() -> None:
    errors, store, outbox, clock = reporter("realtime")
    errors.report(event("realtime | server | Refreshing failed"))

    clock.advance(minutes=59)
    errors.resolve_quiet(datetime.timedelta(hours=1))
    assert store.episodes[0].resolved_at is None

    clock.advance(minutes=1)
    errors.resolve_quiet(datetime.timedelta(hours=1))
    assert store.episodes[0].resolved_at == clock.now
    assert len(outbox.sent) == 2


def test_an_error_that_comes_back_after_being_resolved_is_mailed_again() -> None:
    errors, store, outbox, clock = reporter("realtime")
    errors.report(event())
    clock.advance(hours=2)
    errors.resolve_quiet(datetime.timedelta(hours=1))

    errors.report(event())

    assert [message["Subject"].startswith("Re:") for message in outbox.sent] == [False, True, False]
    assert len(store.episodes) == 2


def test_a_report_that_could_not_be_sent_is_sent_with_the_next_occurrence() -> None:
    store, clock = MemoryEpisodeStore(), Clock()
    down = ErrorReporter("build", store, Outbox(failing=True), "owner@example.com", clock)
    down.report(event())

    outbox = Outbox()
    ErrorReporter("build", store, outbox, "owner@example.com", clock).report(event())

    assert len(outbox.sent) == 1
    assert store.episodes[0].report_ses_message_id == "ses-1"


def test_the_root_logger_feeds_the_reporter_with_unformatted_kinds() -> None:
    errors, store, outbox, _ = reporter()
    error_mail = ErrorMail("build", errors)
    error_mail.start()

    log = logging.getLogger("depot_trips_gtfs.example")
    log.error("Stop %s is missing", "F01507")
    log.error("Stop %s is missing", "F01506")
    log.warning("Not an error")
    try:
        raise ValueError("bad row")
    except ValueError:
        log.exception("Reading the sheet failed")
    log.error(
        "Invalid export", extra={"error_kind": "foi: invalid export for abc123", "mail_subject": "No valid sheets"}
    )
    error_mail.finish(succeeded=False)

    assert [message["Subject"] for message in outbox.sent] == [
        "Stop F01507 is missing",
        "Reading the sheet failed",
        "No valid sheets",
    ]
    assert [episode.kind for episode in store.episodes] == [
        "build | depot_trips_gtfs.example | Stop %s is missing",
        "build | depot_trips_gtfs.example | Reading the sheet failed | ValueError",
        "foi: invalid export for abc123",
    ]
    assert store.episodes[0].message == "Stop F01507 is missing"
    assert "ValueError: bad row" in store.episodes[1].traceback


def test_a_subject_made_from_a_message_leaves_room_for_its_reply() -> None:
    long = "Not uploading the feed: gtfsclean can't read it\nParsing GTFS feed …"

    assert _subject_from(long) == "Not uploading the feed: gtfsclean c…"
    assert len("Re: " + _subject_from(long)) == 40
    assert failure_subject("build", ValueError("bad row")) == "build failed: ValueError"


def test_an_error_from_before_subjects_were_kept_still_gets_its_reply() -> None:
    errors, store, outbox, _ = reporter()
    errors.report(event())
    store.episodes[0].subject = None

    ErrorReporter("build", store, outbox, "owner@example.com").resolve_unseen()

    assert outbox.sent[-1]["Subject"] == "Re: Download failed: 503"


def test_every_subject_in_the_code_fits_in_a_reply_too() -> None:
    # As written in the code, e.g. "No valid reply from BKV in {NO_REPLY_DAYS} days", with the names filled in.
    subjects = [
        re.sub(r"\{\w+\}", "99", subject)
        for path in SOURCES.rglob("*.py")
        for subject in re.findall(r'"mail_subject": f?"([^"]+)"', path.read_text(encoding="utf-8"))
        # The outages' own tests check theirs.
        if "{outage." not in subject
    ]

    assert len(subjects) >= 9
    assert [subject for subject in subjects if len(f"Re: {subject}") > 40] == []
