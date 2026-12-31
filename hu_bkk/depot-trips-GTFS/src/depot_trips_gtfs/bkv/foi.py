"""Freedom-of-information requests to BKV for its depot runs: when to ask, for which days, and what comes back.

Each request goes from its own address, `<token>@<MAIL_DOMAIN>`, to FOI_RECIPIENT. The first asks for the next 30
days; each valid reply (an .xlsx export of the runs) brings a request for the 15 days after the last ones asked for.
No request asks for days the latest BKK GTFS doesn't cover. Mail to the subdomain lands in `inbox_uri()`; every mail
is forwarded to MAIL_OWNER.
"""

import csv
import datetime
import io
import logging
import os
import secrets
import string
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
from pathlib import Path, PurePosixPath
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select

from depot_trips_gtfs import mail, storage
from depot_trips_gtfs.bkv.sheet import read_sheet
from depot_trips_gtfs.bkv.workdays import working_day_after, working_day_before
from depot_trips_gtfs.database import (
    FoiRequest,
    MailVerdict,
    ReceivedMail,
    engine_from_environment,
    session_factory,
    upgrade,
)
from depot_trips_gtfs.gtfs import GtfsArchive, parse_date
from depot_trips_gtfs.notify import utc_now
from depot_trips_gtfs.outage import reading_bkk_schedule_feed

logger = logging.getLogger(__name__)

EXPORT_SUFFIX = ".xlsx"
ZIP_SUFFIX = ".zip"
# Caps on what a ZIP reply may unpack to.
MOST_ZIPPED_WORKBOOKS = 100
LARGEST_ZIPPED_WORKBOOK_BYTES = 50 * 1024 * 1024

FIRST_PERIOD_DAYS = 30
NEXT_PERIOD_DAYS = 15
NO_REPLY_DAYS = 35
TOKEN_LENGTH = 6
TOKEN_ALPHABET = string.ascii_lowercase + string.digits
LOCAL_TIMEZONE = ZoneInfo("Europe/Budapest")

# When the next request may go: DUE_WORKING_DAYS before the sheets run out, and after a fast reply (within
# FAST_REPLY_WITHIN of its request) not before the WAIT_WORKING_DAYS-th working day after it, else SLOW_REPLY_WAIT
# after it.
DUE_WORKING_DAYS = 10
WAIT_WORKING_DAYS = 2
FAST_REPLY_WITHIN = datetime.timedelta(days=15)
SLOW_REPLY_WAIT = datetime.timedelta(hours=3)
# Requests go out within these hours, at a random moment up to RANDOM_DELAY_SECONDS after they may.
SENDING_OPENS = datetime.time(8, 0)
SENDING_CLOSES = datetime.time(23, 30)
RANDOM_DELAY_SECONDS = 3599
# How often the FOI CronJob runs: a run sends a request whose moment comes before the next run does.
RUN_INTERVAL = datetime.timedelta(hours=1)

SUBJECT = "Kocsiszíni menetek rendje, {first} – {last}"
BODY = """\
Tisztelt Budapesti Közlekedési Zrt.!

Az információs önrendelkezési jogról és az információszabadságról szóló 2011. évi CXII. törvény (a továbbiakban: \
Infotv.) 28. § (1) bekezdése alapján a következő adatigénylést terjesztem elő.

Kérem, szíveskedjen elektronikus másolatban, .xlsx formátumban megküldeni részemre (a korábbi, \
https://kimittud.hu/request/kocsiszini_menetek_rendje oldalon olvasható közadatigénylésemre adott válaszukhoz \
hasonlóan, azzal megegyező formátumban) a {first}{from_suffix} {last}-ig tartó időszak egyes napjain Önök által üzemeltetett valamennyi kocsiszíni \
(kocsiszínbe tartó vagy onnan induló, villamos által teljesített, menetrendben meghirdetett, közforgalmú menet \
teljesítésével összefüggő, annak érkezési megállójától induló vagy indulási megállójához tartó) menet…
• ForTe-viszonylatszámát (pl.: 3010)
• a tevékenység viszonylatszámát (pl.: 3KT01)
• menetrendtípusát (pl.: RAA)
• naptípusát (pl.: HP)
• menetrendszámát (pl.: D27030)
• forgalmi számát
• a tevékenység forgalmi számát
• kapcsolódó telephelyét (pl.: VKU)
• járműtípusát (pl.: KCS7)
• tevékenységét (GF vagy FG)
• kezdő időpontját (óra:perc)
• végző időpontját (óra:perc)
• kezdés helyének ForTe-megállókódját (pl.: F02578)
• kezdés helyének megállónevét
• végzés helyének ForTe-megállókódját (pl.: F01184)
• végzés helyének megállónevét
• szállít-e utasokat (I / N)
• útvonalvezetését (pl.: CT52)
• az útvonal hosszát méterben.

Az Infotv. 30. § (2) bekezdése szerint kérem, hogy az igényelt adatokat elektronikus úton szíveskedjen részemre a \
feladó e-mail címre megküldeni.

Kérem, hogy abban az esetben, ha az igényelt adatoknak csak egy részét tekinti megismerhetőnek, az Infotv. 30. § (1) \
bekezdése alapján azokat az adatigénylés részbeni megtagadásával együtt küldje meg számomra.

A Nemzeti Adatvédelmi és Információszabadság Hatóság NAIH/2015/4710/2/V. számú állásfoglalásából következően a \
jelen adatigénylés az Infotv. 29. § (1b) bekezdése alapján nem tagadható meg, mivel tartalmazza az adatigénylő nevét \
és elérhetőségét. Ezen túlmenő adatok megadását az adatkezelő NAIH állásfoglalás szerint nem kérheti, továbbá nem \
jogosult a személyazonosság ellenőrzésére sem.

{thanks}

Üdvözlettel:
{sender_name}
"""
FIRST_THANKS = "Segítő együttműködésüket és munkájukat előre is köszönöm!"
THANKS = "Előző adatigénylésemre adott {fast}válaszukat és munkájukat ezúton is köszönöm szépen!"
FAST_REPLY = datetime.timedelta(days=10)


@dataclass(frozen=True)
class Period:
    first: datetime.date
    last: datetime.date


def next_period(
    sent: Sequence[FoiRequest], today: datetime.date, coverage: tuple[datetime.date, datetime.date]
) -> Period | None:
    """The days the next request asks for, or None while the last one awaits its reply or the GTFS ends first."""
    coverage_start, coverage_end = coverage
    tomorrow = today + datetime.timedelta(days=1)

    if not sent:
        first, length = max(tomorrow, coverage_start), FIRST_PERIOD_DAYS
    else:
        latest = max(sent, key=lambda request: request.last_day)
        if latest.replied_at is None:
            return None

        first = max(latest.last_day + datetime.timedelta(days=1), tomorrow, coverage_start)
        length = NEXT_PERIOD_DAYS

    last = min(first + datetime.timedelta(days=length - 1), coverage_end)

    return Period(first, last) if first <= last else None


def may_go_from(answered: FoiRequest) -> datetime.datetime:
    """The first moment the request after this answered one may go: DUE_WORKING_DAYS before its sheets run out, and
    not too soon after its reply."""
    assert answered.sent_at is not None and answered.replied_at is not None
    sheets_end = max(answered.sheet_days) if answered.sheet_days else answered.last_day
    due = _midnight(working_day_before(sheets_end, DUE_WORKING_DAYS))

    replied = answered.replied_at.astimezone(LOCAL_TIMEZONE)
    if answered.replied_at - answered.sent_at <= FAST_REPLY_WITHIN:
        wait_ends = _midnight(working_day_after(replied.date(), WAIT_WORKING_DAYS))
    else:
        wait_ends = replied + SLOW_REPLY_WAIT

    return max(due, wait_ends)


def human_moment(earliest: datetime.datetime, random_seconds: Callable[[int], int]) -> datetime.datetime:
    """A moment to send at, as a person might: within the sending hours, up to RANDOM_DELAY_SECONDS after the earliest
    moment, but never on a later day than the earliest moment's sending hours, since the FOI deadline counts from the
    day a request is sent."""
    earliest = earliest.astimezone(LOCAL_TIMEZONE)
    opens = _at(earliest.date(), SENDING_OPENS)

    if earliest < opens:
        start = opens
    elif earliest > _at(earliest.date(), SENDING_CLOSES):
        start = _at(earliest.date() + datetime.timedelta(days=1), SENDING_OPENS)
    else:
        start = earliest

    seconds_left_today = int((_at(start.date(), SENDING_CLOSES) - start).total_seconds())

    return start + datetime.timedelta(seconds=random_seconds(min(RANDOM_DELAY_SECONDS, seconds_left_today)))


def _local(moment: datetime.datetime) -> str:
    return f"{moment.astimezone(LOCAL_TIMEZONE):%Y-%m-%d %H:%M:%S %Z}"


def _midnight(day: datetime.date) -> datetime.datetime:
    return _at(day, datetime.time())


def _at(day: datetime.date, moment: datetime.time) -> datetime.datetime:
    return datetime.datetime.combine(day, moment, tzinfo=LOCAL_TIMEZONE)


def from_suffix(day: datetime.date) -> str:
    """-tól or -től after the day's number, by the vowels of how it is said: három, hat, nyolc, húsz and harminc
    take -tól; egy, kettő, négy, öt, hét, kilenc and tíz take -től."""
    number = day.day
    back_vowels = number in (20, 30) or number % 10 in (3, 6, 8)

    return "-tól" if back_vowels else "-től"


def subject(period: Period) -> str:
    return SUBJECT.format(first=period.first.isoformat(), last=period.last.isoformat())


def thanks(previous: FoiRequest | None) -> str:
    """Thanks for the reply to the previous request, a fast one if it came within FAST_REPLY; the first request,
    with nothing to thank for yet, thanks in advance."""
    if previous is None or previous.sent_at is None or previous.replied_at is None:
        return FIRST_THANKS

    fast = previous.replied_at - previous.sent_at <= FAST_REPLY

    return THANKS.format(fast="gyors " if fast else "")


def body(period: Period, previous: FoiRequest | None = None) -> str:
    return BODY.format(
        first=period.first.isoformat(),
        from_suffix=from_suffix(period.first),
        last=period.last.isoformat(),
        thanks=thanks(previous),
        sender_name=os.environ["FOI_SENDER_NAME"],
    )


def inbox_uri() -> str:
    """Where SES stores the mail it receives for MAIL_DOMAIN."""
    return f"s3://{os.environ['MAIL_BUCKET']}/{os.environ['FOI_INBOX_PREFIX']}"


def outbox_uri() -> str:
    """Where the requests sent to BKV are kept, as they were sent."""
    return f"s3://{os.environ['MAIL_BUCKET']}/{os.environ['FOI_OUTBOX_PREFIX']}"


def address_of(token: str) -> str:
    return f"{token}@{mail.mail_domain()}"


def new_token(used: set[str], choose: Callable[[str], str] = secrets.choice) -> str:
    while True:
        token = "".join(choose(TOKEN_ALPHABET) for _ in range(TOKEN_LENGTH))
        if token not in used:
            return token


def request_message(request: FoiRequest, previous: FoiRequest | None = None) -> EmailMessage:
    period = Period(request.first_day, request.last_day)
    message = mail.new_message(
        Address(os.environ["FOI_SENDER_NAME"], request.token, mail.mail_domain()),
        os.environ["FOI_RECIPIENT"],
        subject(period),
        body(period, previous),
    )
    message["Bcc"] = mail.owner_address()

    return message


class FoiStore(Protocol):
    def requests(self) -> list[FoiRequest]: ...

    def mail(self) -> list[ReceivedMail]: ...

    def save(self, item: FoiRequest | ReceivedMail) -> None: ...


@dataclass
class MemoryFoiStore:
    saved_requests: list[FoiRequest] = field(default_factory=list)
    saved_mail: list[ReceivedMail] = field(default_factory=list)

    def requests(self) -> list[FoiRequest]:
        return list(self.saved_requests)

    def mail(self) -> list[ReceivedMail]:
        return list(self.saved_mail)

    def save(self, item: FoiRequest | ReceivedMail) -> None:
        items: list = self.saved_requests if isinstance(item, FoiRequest) else self.saved_mail
        if all(item is not known for known in items):
            item.id = len(items) + 1
            items.append(item)


class DatabaseFoiStore:
    def __init__(self, engine: Engine) -> None:
        self.sessions = session_factory(engine)

    def requests(self) -> list[FoiRequest]:
        with self.sessions() as session:
            return list(session.scalars(select(FoiRequest).order_by(FoiRequest.first_day)))

    def mail(self) -> list[ReceivedMail]:
        with self.sessions() as session:
            return list(session.scalars(select(ReceivedMail).order_by(ReceivedMail.id)))

    def save(self, item: FoiRequest | ReceivedMail) -> None:
        with self.sessions() as session:
            session.add(item)
            session.commit()


@dataclass(frozen=True)
class MailServices:
    list_inbox: Callable[[], Iterable[str]]
    read: Callable[[str], bytes]
    archive: Callable[[bytes, str], None]
    send: mail.Sender
    # Keeps a sent request: its bytes, Bcc header included, at the given URI.
    save_sent: Callable[[bytes, str], None]


class FoiRequests:
    def __init__(
        self,
        store: FoiStore,
        services: MailServices,
        clock: Callable[[], datetime.datetime] = utc_now,
        wait: Callable[[float], None] = time.sleep,
        random_seconds: Callable[[int], int] = lambda most: secrets.randbelow(most + 1),
        horizon: datetime.timedelta = RUN_INTERVAL,
    ) -> None:
        """`horizon` is how far ahead a run looks for a moment to send at and waits for it: until the next run."""
        self.store = store
        self.services = services
        self.clock = clock
        self.wait = wait
        self.random_seconds = random_seconds
        self.horizon = horizon

    def ingest_inbox(self) -> None:
        """Record each mail SES stored since the last run, and take a valid export as its request's reply."""
        known = {received.s3_uri for received in self.store.mail()}
        requests_by_token = {request.token: request for request in self.store.requests()}

        for uri in self.services.list_inbox():
            if uri not in known:
                self.store.save(self._record(uri, self.services.read(uri), requests_by_token))

    def forward_pending(self) -> None:
        requests_by_id = {request.id: request for request in self.store.requests()}

        for received in self.store.mail():
            if received.forwarded_at is not None:
                continue

            request = requests_by_id.get(received.request_id) if received.request_id is not None else None
            try:
                raw = self.services.read(received.s3_uri)
                self.services.send(mail.forwarded(raw, received.recipient, _forwarding_note(received, request)))
            except Exception:
                logger.exception(
                    "Forwarding %s failed; trying again next run",
                    received.s3_uri,
                    extra={"mail_subject": "Forwarding BKV's reply failed"},
                )
                continue

            received.forwarded_at = self.clock()
            self.store.save(received)

    def report_open_problems(self) -> None:
        """Log, every run until it is settled, each request whose reply is overdue or came without a valid export."""
        now = self.clock()
        mail_by_request: dict[int, list[ReceivedMail]] = {}
        for received in self.store.mail():
            if received.request_id is not None:
                mail_by_request.setdefault(received.request_id, []).append(received)

        for request in self.store.requests():
            if request.sent_at is None or request.replied_at is not None:
                continue

            invalid = [m for m in mail_by_request.get(request.id, []) if m.verdict == "invalid_export"]
            if invalid:
                names = ", ".join(name for m in invalid for name in m.attachment_names)
                logger.error(
                    "%s got replies, but no valid export of the runs %s – %s: %s",
                    address_of(request.token),
                    request.first_day,
                    request.last_day,
                    names,
                    extra={
                        "error_kind": f"foi: invalid export for {request.token}",
                        "mail_subject": "BKV's reply has no valid sheets",
                    },
                )

            if now - request.sent_at >= datetime.timedelta(days=NO_REPLY_DAYS):
                logger.error(
                    "No valid reply to %s, which asked on %s for the runs %s – %s",
                    address_of(request.token),
                    request.sent_at.astimezone(LOCAL_TIMEZONE).date(),
                    request.first_day,
                    request.last_day,
                    extra={
                        "error_kind": f"foi: no reply to {request.token}",
                        "mail_subject": f"No valid reply from BKV in {NO_REPLY_DAYS} days",
                    },
                )

    def is_request_due(self) -> bool:
        requests = self.store.requests()
        sent = [request for request in requests if request.sent_at is not None]
        if len(sent) < len(requests) or not sent:
            return True

        return max(sent, key=lambda request: request.last_day).replied_at is not None

    def send_due_request(self, coverage: tuple[datetime.date, datetime.date]) -> FoiRequest | None:
        """Send the next request, or one a failed run left unsent, for the days due now, at its own moment.

        The run that first finds that the request may go gives it a human-looking moment, `send_after`; the run
        before that moment waits for it, then sends."""
        requests = self.store.requests()
        sent = [request for request in requests if request.sent_at is not None]
        unsent = next((request for request in requests if request.sent_at is None), None)
        now = self.clock()

        period = next_period(sent, now.astimezone(LOCAL_TIMEZONE).date(), coverage)
        if period is None:
            logger.info("No request due: %s", _waiting_reason(sent, coverage))

            return None

        previous = max(sent, key=lambda request: request.last_day) if sent else None
        if unsent is None:
            may_go = may_go_from(previous) if previous else now
            if now < may_go:
                logger.info("No request due until %s", _local(may_go))

                return None

            unsent = FoiRequest(
                token=new_token(self._used_tokens(requests)),
                created_at=now,
                send_after=human_moment(now, self.random_seconds),
            )

        request = unsent
        request.first_day, request.last_day = period.first, period.last
        self.store.save(request)

        send_after = request.send_after or now
        if send_after >= now + self.horizon:
            logger.info("The request for the runs %s – %s goes at %s", period.first, period.last, _local(send_after))

            return None

        if send_after > now:
            logger.info("Waiting until %s to send the request", _local(send_after))
            self.wait((send_after - now).total_seconds())

        message = request_message(request, previous)
        # Taken before sending: sending removes the Bcc header.
        message_bytes = message.as_bytes()
        request.ses_message_id = self.services.send(message)
        request.sent_at = self.clock()
        self.store.save(request)
        logger.info(
            "Sent the request for the runs %s – %s from %s", period.first, period.last, address_of(request.token)
        )
        self._save_sent(message, message_bytes)

        return request

    def _save_sent(self, message: EmailMessage, message_bytes: bytes) -> None:
        """Keep the sent request in the outbox; a failure there doesn't undo the sending, only gets reported."""
        uri = outbox_uri() + mail.eml_name(message, self.clock())
        try:
            self.services.save_sent(message_bytes, uri)
        except Exception:
            logger.exception(
                "Saving the sent request to %s failed", uri, extra={"mail_subject": "Sent FOI request wasn't saved"}
            )

            return

        logger.info("Saved the sent request as %s", uri)

    def _used_tokens(self, requests: list[FoiRequest]) -> set[str]:
        tokens = {request.token for request in requests}
        tokens |= {received.recipient.split("@")[0] for received in self.store.mail() if received.recipient}

        return tokens

    def _record(self, uri: str, raw: bytes, requests_by_token: dict[str, FoiRequest]) -> ReceivedMail:
        message = mail.parse(raw)
        recipients = mail.addresses_of(message, mail.mail_domain())
        request = next(
            (requests_by_token[a.split("@")[0]] for a in recipients if a.split("@")[0] in requests_by_token), None
        )
        received = ReceivedMail(
            s3_uri=uri,
            message_id=message.get("Message-ID"),
            received_at=mail.received_at(message, self.clock()),
            recipient=address_of(request.token) if request else (recipients[0] if recipients else None),
            request_id=request.id if request else None,
            sender=str(message.get("From", "")) or None,
            subject=str(message.get("Subject", "")) or None,
            attachment_names=[part.get_filename() or "" for part in message.walk() if part.get_filename()],
        )
        received.verdict = self._verdict(message, received, request)
        logger.info("Received %s for %s: %s", uri, received.recipient, received.verdict)

        return received

    def _verdict(self, message: EmailMessage, received: ReceivedMail, request: FoiRequest | None) -> MailVerdict:
        if request is None:
            return "unknown_recipient"

        workbooks = _workbooks(message, received.s3_uri)
        if not workbooks:
            return "no_attachment"

        archived_days = []
        for name, payload in workbooks:
            try:
                sheet_day = _sheet_day(payload)
            except Exception as error:
                logger.warning("%s in %s isn't a valid export: %s", name, received.s3_uri, error)
                continue

            uri = export_uri(sheet_day)
            self.services.archive(payload, uri)
            archived_days.append(sheet_day)
            request.export_uris = sorted({*(request.export_uris or []), uri})
            logger.info("Archived %s as %s", name, uri)

        if not archived_days:
            return "invalid_export"

        request.sheet_days = sorted({*(request.sheet_days or []), *archived_days})
        request.replied_at = request.replied_at or received.received_at
        self.store.save(request)

        missing = _missing_days(request)
        if missing:
            logger.warning(
                "The replies to %s have no sheet for %s", address_of(request.token), ", ".join(map(str, missing))
            )

        return "valid_export"


def export_uri(day: datetime.date) -> str:
    """Where a day's sheet is archived, in the public bucket."""
    return f"s3://{os.environ['PUBLIC_BUCKET']}/{os.environ['FOI_EXPORT_KEY'].format(day=day.isoformat())}"


def _workbooks(message: EmailMessage, uri: str) -> list[tuple[str, bytes]]:
    """The .xlsx attachments, and the .xlsx files inside .zip attachments, each with its name."""
    workbooks = []
    for part in message.walk():
        name = part.get_filename() or ""
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue

        if name.lower().endswith(EXPORT_SUFFIX):
            workbooks.append((name, payload))
        elif name.lower().endswith(ZIP_SUFFIX):
            workbooks.extend(_zipped_workbooks(name, payload, uri))

    return workbooks


def _zipped_workbooks(name: str, payload: bytes, uri: str) -> list[tuple[str, bytes]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as error:
        logger.warning("%s in %s isn't a readable ZIP: %s", name, uri, error)

        return []

    members = [
        member
        for member in archive.infolist()
        if not member.is_dir()
        and member.filename.lower().endswith(EXPORT_SUFFIX)
        and not member.filename.startswith("__MACOSX/")
        and not PurePosixPath(member.filename).name.startswith("._")
    ]
    if len(members) > MOST_ZIPPED_WORKBOOKS:
        logger.warning("%s in %s has %d workbooks; taking the first %d", name, uri, len(members), MOST_ZIPPED_WORKBOOKS)
        members = members[:MOST_ZIPPED_WORKBOOKS]

    workbooks = []
    for member in members:
        member_name = f"{name}/{member.filename}"
        # Read with a cap, whatever the ZIP's header claims, so a zip bomb can't fill the memory.
        with archive.open(member) as file:
            data = file.read(LARGEST_ZIPPED_WORKBOOK_BYTES + 1)

        if len(data) > LARGEST_ZIPPED_WORKBOOK_BYTES:
            logger.warning("%s in %s is over %d bytes; leaving it out", member_name, uri, LARGEST_ZIPPED_WORKBOOK_BYTES)
            continue

        workbooks.append((member_name, data))

    return workbooks


def _sheet_day(payload: bytes) -> datetime.date:
    """The reference day of a sheet with runs. Raises an exception saying what is wrong with it otherwise."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "export.xlsx"
        path.write_bytes(payload)
        sheet = read_sheet(path)

    if not sheet.rows:
        raise ValueError("The worksheets have no GF or FG runs")

    return sheet.reference_date


def _missing_days(request: FoiRequest) -> list[datetime.date]:
    have = set(request.sheet_days or [])
    days = (request.last_day - request.first_day).days + 1

    return [
        day
        for day in (request.first_day + datetime.timedelta(days=offset) for offset in range(days))
        if day not in have
    ]


def _forwarding_note(received: ReceivedMail, request: FoiRequest | None) -> str:
    if request is None:
        return "No FOI request was sent from this address."

    verdicts = {
        "valid_export": _archived_note(request),
        "invalid_export": "Its .xlsx files aren't valid exports of the depot runs.",
        "no_attachment": "It has no .xlsx file, attached or zipped.",
    }

    return (
        f"Reply to the FOI request for {request.first_day} – {request.last_day}. {verdicts.get(received.verdict, '')}"
    )


def _archived_note(request: FoiRequest) -> str:
    days = request.sheet_days or []
    if not days:
        return ""

    folder = export_uri(days[0]).rsplit("/", 1)[0] + "/"
    note = f"Its {len(days)} sheets ({days[0]} – {days[-1]}) were archived under {folder}."
    missing = _missing_days(request)

    return f"{note} No sheet came for {', '.join(map(str, missing))}." if missing else note


def _waiting_reason(sent: Sequence[FoiRequest], coverage: tuple[datetime.date, datetime.date]) -> str:
    if sent and max(sent, key=lambda request: request.last_day).replied_at is None:
        return "the last request awaits its reply"

    return f"BKK's GTFS ends on {coverage[1]}, before the next days to ask for"


def current_coverage(gtfs: Path | None) -> tuple[datetime.date, datetime.date]:
    """The days the given GTFS covers, or BKK's current one, read from its feed_info.txt without the rest."""
    if gtfs is not None:
        return GtfsArchive(gtfs).coverage()

    with reading_bkk_schedule_feed():
        feed_info = storage.read_zip_member_http(os.environ["BKK_GTFS_URL"], "feed_info.txt").decode("utf-8-sig")

    row = next(csv.DictReader(io.StringIO(feed_info)))

    return parse_date(row["feed_start_date"]), parse_date(row["feed_end_date"])


def aws_services() -> MailServices:
    def archive(payload: bytes, uri: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.xlsx"
            path.write_bytes(payload)
            storage.upload(path, uri, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    return MailServices(
        list_inbox=lambda: storage.list_uris(inbox_uri()),
        read=storage.read_bytes,
        archive=archive,
        send=mail.send,
        save_sent=lambda message_bytes, uri: storage.upload_bytes(message_bytes, uri, "message/rfc822"),
    )


def dry_run_services() -> MailServices:
    """Reads the inbox where it can, and prints what it would send and archive instead of doing it."""

    def list_inbox() -> Iterable[str]:
        try:
            return list(storage.list_uris(inbox_uri()))
        except Exception as error:
            logger.warning("Can't list the inbox (%s); going on without it", error)

            return []

    def archive(payload: bytes, uri: str) -> None:
        print(f"Would archive {len(payload)} bytes as {uri}")

    def send(message: EmailMessage) -> str:
        headers = "\n".join(f"{name}: {message[name]}" for name in ("From", "To", "Bcc", "Subject") if message[name])
        text = message.get_body(("plain",))
        print(f"Would send:\n{headers}\n\n{text.get_content() if text else ''}")

        return mail.save_dry_run(message) if mail.is_dry_run() else "dry-run"

    def save_sent(message_bytes: bytes, uri: str) -> None:
        print(f"Would keep the sent request ({len(message_bytes)} bytes) as {uri}")

    return MailServices(list_inbox=list_inbox, read=storage.read_bytes, archive=archive, send=send, save_sent=save_sent)


def run_foi(gtfs: Path | None, dry_run: bool) -> None:
    """One run: take in new mail, forward it, report open problems, and send the request that is due.

    With MAIL_DRY_RUN set, it is a dry run too: nothing it 'sent' is recorded, so going live sends it for real."""
    dry_run = dry_run or mail.is_dry_run()
    engine = engine_from_environment()
    if engine is None and not dry_run:
        raise SystemExit("FOI requests keep their state in PostgreSQL: set POSTGRES_HOST and its siblings")

    if engine is not None:
        upgrade(engine)

    store: FoiStore
    if dry_run:
        database = DatabaseFoiStore(engine) if engine is not None else None
        store = MemoryFoiStore(database.requests(), database.mail()) if database else MemoryFoiStore()
        # A dry run shows the request it would send at once, whenever its moment is, instead of waiting for it.
        requests = FoiRequests(
            store,
            dry_run_services(),
            wait=lambda seconds: print(f"Would wait {seconds:.0f} s"),
            horizon=datetime.timedelta(days=366),
        )
    else:
        assert engine is not None
        requests = FoiRequests(DatabaseFoiStore(engine), aws_services())

    requests.ingest_inbox()
    requests.forward_pending()
    requests.report_open_problems()
    if requests.is_request_due():
        requests.send_due_request(current_coverage(gtfs))
