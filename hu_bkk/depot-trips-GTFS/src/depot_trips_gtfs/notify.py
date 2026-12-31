"""Error mail: one mail when an error starts, and one reply to it when the error is resolved.

An error's kind is the command, the logger and the unformatted message (plus the exception's class), unless the
record names its own with `extra={"error_kind": ...}`. The mail's subject is the record's `mail_subject`, given the
same way, or else its message, cut. The mail ends with the record's `mail_details`, or else its
traceback. While a kind's episode is open, repeats only count. A job's episode is resolved by its next successful run
that doesn't log it again; the realtime server's after an hour without it.
"""

import contextlib
import datetime
import logging
import os
import queue
import socket
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from logging.handlers import QueueHandler, QueueListener
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select

from depot_trips_gtfs import mail
from depot_trips_gtfs.database import ErrorEpisode, engine_from_environment, session_factory, upgrade

logger = logging.getLogger(__name__)

REPORTER_LOCAL_PART = "depot-trips-gtfs"
QUIET_BEFORE_RESOLVED = {"realtime": datetime.timedelta(hours=1)}
QUIET_CHECK_SECONDS = 60
REPLY_PREFIX = "Re: "
# The longest subject. One made from a message is cut short enough for its reply to fit too.
SUBJECT_LENGTH = 40
LOCAL_TIMEZONE = ZoneInfo("Europe/Budapest")


class EpisodeStore(Protocol):
    def open_episode(self, kind: str) -> ErrorEpisode | None: ...

    def open_episodes(self, command: str) -> list[ErrorEpisode]: ...

    def save(self, episode: ErrorEpisode) -> None: ...


@dataclass
class MemoryEpisodeStore:
    episodes: list[ErrorEpisode] = field(default_factory=list)

    def open_episode(self, kind: str) -> ErrorEpisode | None:
        return next((e for e in self.episodes if e.kind == kind and e.resolved_at is None), None)

    def open_episodes(self, command: str) -> list[ErrorEpisode]:
        return [e for e in self.episodes if e.command == command and e.resolved_at is None]

    def save(self, episode: ErrorEpisode) -> None:
        if all(episode is not known for known in self.episodes):
            self.episodes.append(episode)


class DatabaseEpisodeStore:
    def __init__(self, engine: Engine) -> None:
        self.sessions = session_factory(engine)

    def open_episode(self, kind: str) -> ErrorEpisode | None:
        with self.sessions() as session:
            query = select(ErrorEpisode).where(ErrorEpisode.kind == kind, ErrorEpisode.resolved_at.is_(None))

            return session.scalars(query).first()

    def open_episodes(self, command: str) -> list[ErrorEpisode]:
        with self.sessions() as session:
            query = select(ErrorEpisode).where(ErrorEpisode.command == command, ErrorEpisode.resolved_at.is_(None))

            return list(session.scalars(query))

    def save(self, episode: ErrorEpisode) -> None:
        with self.sessions() as session:
            session.add(episode)
            session.commit()


@dataclass(frozen=True)
class ErrorEvent:
    kind: str
    subject: str
    message: str
    # What goes at the end of the mail: the traceback, or the record's own `mail_details`.
    traceback: str


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class ErrorReporter:
    def __init__(
        self,
        command: str,
        store: EpisodeStore,
        send: mail.Sender,
        recipient: str,
        clock: Callable[[], datetime.datetime] = utc_now,
    ) -> None:
        self.command = command
        self.store = store
        self.send = send
        self.recipient = recipient
        self.clock = clock
        self.host = socket.gethostname()
        self.seen_kinds: set[str] = set()

    def report(self, event: ErrorEvent) -> None:
        self.seen_kinds.add(event.kind)
        now = self.clock()
        episode = self._guarded(lambda: self.store.open_episode(event.kind))

        if episode is None:
            episode = ErrorEpisode(
                command=self.command,
                kind=event.kind,
                subject=event.subject,
                message=event.message,
                traceback=event.traceback,
                first_seen=now,
                last_seen=now,
                occurrences=1,
            )
        else:
            episode.occurrences += 1
            episode.last_seen = now

        if episode.report_ses_message_id is None:
            episode.report_ses_message_id = self._send(self._report_mail(episode))
        self._guarded(lambda: self.store.save(episode))

    def resolve_unseen(self) -> None:
        """After a successful run: close this command's episodes the run didn't log again."""
        for episode in self._guarded(lambda: self.store.open_episodes(self.command)) or []:
            if episode.kind not in self.seen_kinds:
                self._resolve(episode)

    def resolve_quiet(self, quiet: datetime.timedelta) -> None:
        now = self.clock()
        for episode in self._guarded(lambda: self.store.open_episodes(self.command)) or []:
            if now - episode.last_seen >= quiet:
                self._resolve(episode)

    def _resolve(self, episode: ErrorEpisode) -> None:
        episode.resolved_at = self.clock()
        if episode.report_ses_message_id is not None:
            episode.resolution_ses_message_id = self._send(self._resolution_mail(episode))
        self._guarded(lambda: self.store.save(episode))

    def _report_mail(self, episode: ErrorEpisode) -> EmailMessage:
        lines = [
            episode.message,
            "",
            f"Command: {episode.command}",
            f"First seen: {_local_time(episode.first_seen)}",
            f"Host: {self.host}",
        ]
        if episode.traceback:
            lines += ["", episode.traceback]

        return mail.new_message(
            mail.app_address(REPORTER_LOCAL_PART), self.recipient, _subject(episode), "\n".join(lines)
        )

    def _resolution_mail(self, episode: ErrorEpisode) -> EmailMessage:
        assert episode.report_ses_message_id is not None and episode.resolved_at is not None
        lines = [
            f"Resolved: {episode.message}",
            "",
            f"First seen: {_local_time(episode.first_seen)}",
            f"Last seen: {_local_time(episode.last_seen)}",
            f"Resolved: {_local_time(episode.resolved_at)}",
            f"Occurrences: {episode.occurrences}",
        ]
        message = mail.new_message(
            mail.app_address(REPORTER_LOCAL_PART), self.recipient, REPLY_PREFIX + _subject(episode), "\n".join(lines)
        )
        message["In-Reply-To"] = mail.message_id_header(episode.report_ses_message_id)
        message["References"] = mail.message_id_header(episode.report_ses_message_id)

        return message

    def _send(self, message: EmailMessage) -> str | None:
        try:
            return self.send(message)
        except Exception as error:
            logger.warning("Couldn't mail %r: %s", message["Subject"], error)

            return None

    def _guarded[T](self, operation: Callable[[], T]) -> T | None:
        """Run a store operation; when the database fails, carry on in memory for the rest of the process."""
        try:
            return operation()
        except Exception as error:
            if isinstance(self.store, MemoryEpisodeStore):
                raise
            logger.warning("The error episodes' database failed (%s); keeping them in memory from now on", error)
            self.store = MemoryEpisodeStore()

            return operation()


class _ErrorQueueHandler(QueueHandler):
    """Queues ERROR records with their kind, message and traceback, keeping the unformatted message for the kind."""

    def __init__(self, records: queue.Queue, command: str) -> None:
        super().__init__(records)
        self.command = command
        self.setLevel(logging.ERROR)
        self.addFilter(lambda record: not record.name.startswith(__name__))

    def prepare(self, record: logging.LogRecord) -> ErrorEvent:
        exception_name = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
        kind = getattr(record, "error_kind", None) or " | ".join(
            part for part in (self.command, record.name, str(record.msg), exception_name) if part
        )
        message = record.getMessage()
        subject = getattr(record, "mail_subject", None) or _subject_from(message)
        trace = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
        details = getattr(record, "mail_details", None) or trace

        return ErrorEvent(kind=kind, subject=subject, message=message, traceback=details)


class _ReporterHandler(logging.Handler):
    def __init__(self, reporter: ErrorReporter) -> None:
        super().__init__()
        self.reporter = reporter

    def handle(self, record: logging.LogRecord | ErrorEvent | datetime.timedelta) -> bool:
        try:
            if isinstance(record, ErrorEvent):
                self.reporter.report(record)
            elif isinstance(record, datetime.timedelta):
                self.reporter.resolve_quiet(record)
        except Exception as error:
            logger.warning("Reporting an error failed: %s", error)

        return True


class ErrorMail:
    """The installed error mail: a queue the root logger feeds, drained by one thread that mails and stores."""

    def __init__(self, command: str, reporter: ErrorReporter) -> None:
        self.command = command
        self.reporter = reporter
        self.records: queue.Queue = queue.Queue()
        self.handler = _ErrorQueueHandler(self.records, command)
        self.listener = QueueListener(self.records, _ReporterHandler(reporter))
        self.stop_checks = threading.Event()
        self.quiet = QUIET_BEFORE_RESOLVED.get(command)

    def start(self) -> None:
        self.listener.start()
        logging.getLogger().addHandler(self.handler)
        if self.quiet is not None:
            threading.Thread(target=self._check_quiet_episodes, name="error-mail-quiet", daemon=True).start()

    def finish(self, succeeded: bool) -> None:
        """Mail what is queued; after a successful job, resolve what it didn't log again."""
        logging.getLogger().removeHandler(self.handler)
        self.stop_checks.set()
        self.listener.stop()
        if succeeded and self.quiet is None:
            with contextlib.suppress(Exception):
                self.reporter.resolve_unseen()

    def _check_quiet_episodes(self) -> None:
        assert self.quiet is not None
        while not self.stop_checks.wait(QUIET_CHECK_SECONDS):
            self.records.put_nowait(self.quiet)


def install_error_mail(command: str) -> ErrorMail | None:
    """Mail ERROR records to NOTIFY_TO, keeping the episodes in the database when there is one."""
    recipient = os.environ.get("NOTIFY_TO")
    if not recipient:
        return None

    store: EpisodeStore = MemoryEpisodeStore()
    engine = engine_from_environment()
    if engine is not None:
        try:
            upgrade(engine)
            store = DatabaseEpisodeStore(engine)
        except Exception as error:
            logger.warning("No database for the error episodes (%s); keeping them in memory", error)

    error_mail = ErrorMail(command, ErrorReporter(command, store, mail.send, recipient))
    error_mail.start()

    return error_mail


def _subject(episode: ErrorEpisode) -> str:
    # Episodes from before subjects were kept have none.
    return episode.subject or _subject_from(episode.message or episode.kind)


def _subject_from(message: str) -> str:
    """A message's first line, cut so that a reply to it still fits."""
    first_line = message.partition("\n")[0].strip()
    longest = SUBJECT_LENGTH - len(REPLY_PREFIX)

    return first_line if len(first_line) <= longest else first_line[: longest - 1].rstrip() + "…"


def failure_subject(command: str, error: BaseException) -> str:
    """The subject for an error no one foresaw, e.g. "build failed: ClientError"."""
    return _subject_from(f"{command} failed: {type(error).__name__}")


def _local_time(moment: datetime.datetime) -> str:
    return moment.astimezone(LOCAL_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %Z")
