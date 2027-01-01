import datetime
import io
import logging
import zipfile
from collections.abc import Callable
from email.message import EmailMessage

import openpyxl
import pytest

from depot_trips_gtfs.bkv import foi
from depot_trips_gtfs.bkv.foi import (
    FoiRequests,
    MailServices,
    MemoryFoiStore,
    Period,
    body,
    from_suffix,
    new_token,
    next_period,
    subject,
)
from depot_trips_gtfs.database import FoiRequest

NOW = datetime.datetime(2026, 11, 16, 9, 17, tzinfo=datetime.UTC)
TODAY = datetime.date(2026, 11, 16)
COVERAGE = (datetime.date(2026, 11, 13), datetime.date(2027, 1, 1))
HEADER = ["Visz.", "MR típ", "Nap-típ", "Forg. szám", "Tev.", "Kezd", "Végez"]
HEADER += ["Kezdés helye", "", "Végzés helye", "", "Utas"]


def day(month: int, number: int) -> datetime.date:
    return datetime.date(2026, month, number)


def request(token: str, first: datetime.date, last: datetime.date, replied: bool = False) -> FoiRequest:
    return FoiRequest(
        token=token,
        first_day=first,
        last_day=last,
        created_at=NOW,
        sent_at=NOW,
        ses_message_id="ses-request",
        replied_at=NOW if replied else None,
    )


def export_workbook(reference_day: datetime.date = datetime.date(2026, 11, 17)) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append([f"Referencia nap dátuma: {reference_day:%Y.%m.%d}"])
    sheet.append(HEADER)
    sheet.append(["3010", "K1", "HP", "12", "GF", "04:31", "04:52", "F01399", "Hungária", "F01507", "Közvágóhíd", "I"])
    sheet.append(["3010", "K1", "HP", "12", "FG", "23:40", "00:05", "F01507", "Közvágóhíd", "F01399", "Hungária", "N"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    return buffer.getvalue()


def received(to: str, attachment: tuple[str, bytes] | None = None, subject_text: str = "Válasz") -> bytes:
    message = EmailMessage()
    message["From"] = "BKV Zrt. <kozadat@bkv.hu>"
    message["To"] = to
    message["Subject"] = subject_text
    message["Date"] = "Tue, 01 Dec 2026 10:00:00 +0100"
    message["Received"] = f"from mail.bkv.hu by inbound-smtp.eu-central-1.amazonaws.com for {to}; 1 Dec 2026"
    message.set_content("Tisztelt Igénylő!")
    if attachment:
        name, payload = attachment
        message.add_attachment(payload, maintype="application", subtype="octet-stream", filename=name)

    return message.as_bytes()


class Services:
    def __init__(self, inbox: dict[str, bytes], sending_fails: bool = False, saving_fails: bool = False) -> None:
        self.inbox = inbox
        self.archived: dict[str, bytes] = {}
        self.sent: list[EmailMessage] = []
        self.outbox: dict[str, bytes] = {}
        self.sending_fails = sending_fails
        self.saving_fails = saving_fails

    def mail_services(self) -> MailServices:
        return MailServices(
            list_inbox=lambda: list(self.inbox),
            read=self.inbox.__getitem__,
            archive=lambda payload, uri: self.archived.__setitem__(uri, payload),
            send=self._send,
            save_sent=self._save_sent,
        )

    def _send(self, message: EmailMessage) -> str:
        if self.sending_fails:
            raise ConnectionError("SES is down")
        self.sent.append(message)

        return f"ses-{len(self.sent)}"

    def _save_sent(self, message_bytes: bytes, uri: str) -> None:
        if self.saving_fails:
            raise ConnectionError("S3 is down")
        self.outbox[uri] = message_bytes


def foi_requests(
    store: MemoryFoiStore,
    services: Services,
    now: datetime.datetime = NOW,
    waits: list[float] | None = None,
    random_seconds: Callable[[int], int] = lambda most: 0,
) -> FoiRequests:
    return FoiRequests(
        store,
        services.mail_services(),
        clock=lambda: now,
        wait=(waits if waits is not None else []).append,
        random_seconds=random_seconds,
    )


def local(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text).replace(tzinfo=foi.LOCAL_TIMEZONE)


def test_the_date_suffix_follows_how_the_day_is_said() -> None:
    back_vowel_days = [number for number in range(1, 32) if from_suffix(datetime.date(2026, 12, number)) == "-tól"]

    assert back_vowel_days == [3, 6, 8, 13, 16, 18, 20, 23, 26, 28, 30]
    assert from_suffix(day(12, 10)) == "-től"
    assert from_suffix(day(12, 17)) == "-től"


def test_the_subject_and_body_name_the_period() -> None:
    period = Period(day(11, 13), day(11, 27))

    assert subject(period) == "Kocsiszíni menetek rendje, 2026-11-13 – 2026-11-27"
    assert "megegyező formátumban) a 2026-11-13-tól 2026-11-27-ig tartó időszak egyes napjain" in body(period)
    assert body(period).startswith("Tisztelt Budapesti Közlekedési Zrt.!\n\nAz információs önrendelkezési jogról")
    assert body(period).endswith("előre is köszönöm!\n\nÜdvözlettel:\nExample Name\n")


def answered_after(delay: datetime.timedelta) -> FoiRequest:
    answered = request("abc123", day(11, 17), day(12, 16), replied=True)
    answered.replied_at = NOW + delay

    return answered


def test_a_reply_within_10_days_is_thanked_as_fast() -> None:
    period = Period(day(12, 17), day(12, 31))
    fast = "Előző adatigénylésemre adott gyors válaszukat és munkájukat ezúton is köszönöm szépen!\n"

    assert fast in body(period, answered_after(datetime.timedelta(days=6)))
    assert fast in body(period, answered_after(datetime.timedelta(days=10)))


def test_a_slower_reply_is_thanked_without_fast() -> None:
    period = Period(day(12, 17), day(12, 31))

    assert "Előző adatigénylésemre adott válaszukat és munkájukat ezúton is köszönöm szépen!\n" in body(
        period, answered_after(datetime.timedelta(days=11))
    )


def test_the_next_request_thanks_for_the_previous_reply() -> None:
    store = MemoryFoiStore()
    store.save(answered_after(datetime.timedelta(days=5, hours=6)))
    services = Services({})

    foi_requests(store, services, now=local("2026-12-02T10:17")).send_due_request(COVERAGE)

    text = services.sent[0].get_body(("plain",))
    assert text is not None and "adott gyors válaszukat" in text.get_content()


def test_the_first_request_asks_for_the_next_30_days() -> None:
    assert next_period([], TODAY, COVERAGE) == Period(day(11, 17), day(12, 16))


def test_no_request_while_the_last_one_awaits_its_reply() -> None:
    assert next_period([request("abc123", day(11, 17), day(12, 16))], TODAY, COVERAGE) is None


def test_a_reply_brings_a_request_for_the_next_15_days() -> None:
    answered = request("abc123", day(11, 17), day(12, 16), replied=True)

    assert next_period([answered], day(12, 1), COVERAGE) == Period(day(12, 17), day(12, 31))


def test_a_late_reply_skips_the_days_already_past() -> None:
    answered = request("abc123", day(11, 17), day(12, 16), replied=True)

    assert next_period([answered], day(12, 20), COVERAGE) == Period(day(12, 21), datetime.date(2027, 1, 1))


def test_a_request_never_asks_for_days_beyond_the_gtfs() -> None:
    answered = request("abc123", day(11, 17), day(12, 16), replied=True)
    short_coverage = (day(11, 13), day(12, 24))

    assert next_period([answered], day(12, 1), short_coverage) == Period(day(12, 17), day(12, 24))
    assert next_period([request("def456", day(12, 17), day(12, 24), replied=True)], day(12, 1), short_coverage) is None


LONG_COVERAGE = (datetime.date(2026, 12, 7), datetime.date(2027, 2, 1))


def answered_fxardt() -> FoiRequest:
    """The first request, answered in 5 days and 6 hours."""
    answered = request("fxardt", day(12, 3), datetime.date(2027, 1, 1), replied=True)
    answered.sent_at = datetime.datetime(2026, 12, 2, 22, 57, tzinfo=datetime.UTC)
    answered.replied_at = datetime.datetime(2026, 12, 8, 5, 38, tzinfo=datetime.UTC)

    return answered


def test_the_next_request_waits_two_working_days_after_a_fast_reply() -> None:
    store = MemoryFoiStore()
    store.save(answered_fxardt())
    services = Services({})

    assert foi_requests(store, services, now=local("2026-12-09T23:59")).send_due_request(LONG_COVERAGE) is None
    assert len(store.requests()) == 1
    assert services.sent == []


def test_the_request_gets_its_moment_once_and_goes_at_it() -> None:
    store = MemoryFoiStore()
    store.save(answered_fxardt())
    services = Services({})
    waits: list[float] = []

    midnight_run = foi_requests(store, services, now=local("2026-12-10T00:17"), random_seconds=lambda most: most)
    assert midnight_run.send_due_request(LONG_COVERAGE) is None
    [_, planned] = store.requests()
    assert planned.send_after == local("2026-12-10T08:59:59")

    foi_requests(store, services, now=local("2026-12-10T07:17")).send_due_request(LONG_COVERAGE)
    assert store.requests()[1].send_after == local("2026-12-10T08:59:59")
    assert services.sent == []

    sent = foi_requests(store, services, now=local("2026-12-10T08:17"), waits=waits).send_due_request(LONG_COVERAGE)
    assert waits == [42 * 60 + 59]
    assert sent is planned
    assert (sent.first_day, sent.last_day) == (datetime.date(2027, 1, 2), datetime.date(2027, 1, 16))
    assert services.sent[0]["Subject"] == "Kocsiszíni menetek rendje, 2027-01-02 – 2027-01-16"


def test_the_moment_stays_within_the_sending_hours_of_its_day() -> None:
    def latest(earliest: str) -> datetime.datetime:
        return foi.human_moment(local(earliest), random_seconds=lambda most: most)

    assert foi.human_moment(local("2026-12-10T05:00"), random_seconds=lambda most: 0) == local("2026-12-10T08:00")
    assert latest("2026-12-10T05:00") == local("2026-12-10T08:59:59")
    assert latest("2026-12-10T14:23") == local("2026-12-10T15:22:59")
    assert latest("2026-12-10T23:00") == local("2026-12-10T23:30")
    assert latest("2026-12-10T23:45") == local("2026-12-11T08:59:59")


def test_a_slow_reply_lets_the_next_request_go_three_hours_after_it() -> None:
    answered = request("slow01", day(11, 1), day(12, 1), replied=True)
    answered.sent_at = local("2026-10-31T10:00")
    answered.replied_at = local("2026-11-20T14:00")

    assert foi.may_go_from(answered) == local("2026-11-20T17:00")


def test_new_tokens_avoid_used_ones() -> None:
    draws = iter("abc123" + "abc123" + "xyz789")

    assert new_token({"abc123"}, choose=lambda _: next(draws)) == "xyz789"


def test_replies_are_recorded_archived_and_forwarded_once() -> None:
    store = MemoryFoiStore()
    store.save(request("abc123", day(11, 17), day(12, 16)))
    services = Services(
        {
            "s3://example-mail-bucket/example/inbox/1": received(
                "abc123@bkv.gy-mate.hu", subject_text="Visszaigazolás"
            ),
            "s3://example-mail-bucket/example/inbox/2": received(
                "abc123@bkv.gy-mate.hu", ("hibas.xlsx", b"not a workbook")
            ),
            "s3://example-mail-bucket/example/inbox/3": received(
                "abc123@bkv.gy-mate.hu", ("menetek.xlsx", export_workbook())
            ),
            "s3://example-mail-bucket/example/inbox/4": received("zzz999@bkv.gy-mate.hu", subject_text="Hírlevél"),
        }
    )
    requests = foi_requests(store, services)

    requests.ingest_inbox()
    requests.forward_pending()
    requests.ingest_inbox()
    requests.forward_pending()

    export_uri = "s3://example-public-bucket/example/export_2026-11-17.xlsx"
    assert [mail.verdict for mail in store.mail()] == [
        "no_attachment",
        "invalid_export",
        "valid_export",
        "unknown_recipient",
    ]
    assert list(services.archived) == [export_uri]
    assert store.requests()[0].export_uris == [export_uri]
    assert store.requests()[0].sheet_days == [day(11, 17)]
    assert store.requests()[0].replied_at == datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.UTC)

    forwarded = services.sent
    assert [message["Subject"] for message in forwarded] == [
        "Fwd: Visszaigazolás",
        "Fwd: Válasz",
        "Fwd: Válasz",
        "Fwd: Hírlevél",
    ]
    assert all(message["To"] == "owner@example.com" for message in forwarded)
    assert forwarded[2]["Reply-To"].addresses[0].addr_spec == "kozadat@bkv.hu"
    attached = [part for part in forwarded[2].iter_attachments() if part.get_content_type() == "message/rfc822"]
    assert len(attached) == 1
    note = forwarded[3].get_body(("plain",))
    assert note is not None and "zzz999@bkv.gy-mate.hu" in note.get_content()


def zipped(*members: tuple[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Kocsiszíni menetek/", b"")
        for name, payload in members:
            archive.writestr(name, payload)

    return buffer.getvalue()


def reply_with(attachment: tuple[str, bytes]) -> tuple[MemoryFoiStore, Services]:
    store = MemoryFoiStore()
    store.save(request("abc123", day(11, 17), day(11, 18)))
    services = Services({"s3://example-mail-bucket/example/inbox/1": received("abc123@bkv.gy-mate.hu", attachment)})
    requests = foi_requests(store, services)
    requests.ingest_inbox()
    requests.forward_pending()

    return store, services


def test_a_zip_of_day_sheets_is_archived_one_sheet_per_day() -> None:
    store, services = reply_with(
        (
            "Kocsiszíni menetek.zip",
            zipped(
                ("Kocsiszíni menetek/Menetrendek_2026.11.17.xlsx", export_workbook(day(11, 17))),
                ("Kocsiszíni menetek/Menetrendek_2026.11.18.xlsx", export_workbook(day(11, 18))),
                ("__MACOSX/Kocsiszíni menetek/._Menetrendek_2026.11.18.xlsx", b"resource fork"),
            ),
        )
    )

    [answered] = store.requests()
    assert store.mail()[0].verdict == "valid_export"
    assert sorted(services.archived) == [
        "s3://example-public-bucket/example/export_2026-11-17.xlsx",
        "s3://example-public-bucket/example/export_2026-11-18.xlsx",
    ]
    assert answered.sheet_days == [day(11, 17), day(11, 18)]
    assert answered.replied_at is not None
    note = services.sent[0].get_body(("plain",))
    assert note is not None
    assert "Its 2 sheets (2026-11-17 – 2026-11-18) were archived under s3://example-public-bucket/example/." in (
        note.get_content()
    )


def test_a_zip_of_broken_sheets_is_an_invalid_export() -> None:
    store, services = reply_with(("menetek.zip", zipped(("menetek/hibas.xlsx", b"not a workbook"))))

    assert store.mail()[0].verdict == "invalid_export"
    assert services.archived == {}
    assert store.requests()[0].replied_at is None


def test_a_zip_without_sheets_has_no_attachment() -> None:
    store, _ = reply_with(("iratok.zip", zipped(("iratok/level.pdf", b"%PDF"))))

    assert store.mail()[0].verdict == "no_attachment"


def test_the_first_request_goes_from_a_new_address_with_a_copy_to_the_owner() -> None:
    store = MemoryFoiStore()
    services = Services({})
    requests = foi_requests(store, services)

    assert requests.is_request_due()
    sent = requests.send_due_request(COVERAGE)

    assert sent is not None and (sent.first_day, sent.last_day) == (day(11, 17), day(12, 16))
    message = services.sent[0]
    assert message["From"] == f"Example Name <{sent.token}@bkv.gy-mate.hu>"
    assert message["To"] == "bkv@bkv.hu"
    assert message["Bcc"] == "owner@example.com"
    assert sent.ses_message_id == "ses-1"
    assert not requests.is_request_due()


def test_a_sent_request_is_kept_in_the_outbox_with_its_bcc_header() -> None:
    services = Services({})

    sent = foi_requests(MemoryFoiStore(), services).send_due_request(COVERAGE)

    assert sent is not None
    [(uri, message_bytes)] = services.outbox.items()
    assert (
        uri
        == "s3://example-mail-bucket/example/outbox/20261116T091700000000Z-kocsiszini-menetek-rendje-2026-11-17-2026-12-16.eml"
    )
    assert b"Bcc: owner@example.com" in message_bytes
    assert f"From: Example Name <{sent.token}@bkv.gy-mate.hu>".encode() in message_bytes


def test_a_request_that_could_not_be_sent_is_not_kept() -> None:
    services = Services({}, sending_fails=True)

    with pytest.raises(ConnectionError):
        foi_requests(MemoryFoiStore(), services).send_due_request(COVERAGE)

    assert services.outbox == {}


def test_a_request_still_counts_as_sent_when_keeping_it_fails(caplog: pytest.LogCaptureFixture) -> None:
    store = MemoryFoiStore()
    services = Services({}, saving_fails=True)

    with caplog.at_level(logging.ERROR):
        sent = foi_requests(store, services).send_due_request(COVERAGE)

    assert sent is not None and sent.sent_at == NOW
    assert store.requests()[0].sent_at == NOW
    assert any("Saving the sent request" in record.getMessage() for record in caplog.records)


def test_a_request_a_failed_run_left_unsent_is_sent_with_its_own_token() -> None:
    store = MemoryFoiStore()
    store.save(FoiRequest(token="unsent", first_day=day(11, 17), last_day=day(12, 16), created_at=NOW))
    services = Services({})

    sent = foi_requests(store, services).send_due_request(COVERAGE)

    assert sent is not None and sent.token == "unsent"
    assert len(store.requests()) == 1


def test_open_problems_are_logged_with_their_own_kinds(caplog: pytest.LogCaptureFixture) -> None:
    store = MemoryFoiStore()
    store.save(request("abc123", day(11, 17), day(12, 16)))
    services = Services(
        {"s3://example-mail-bucket/example/inbox/1": received("abc123@bkv.gy-mate.hu", ("x.xlsx", b"?"))}
    )
    late = NOW + datetime.timedelta(days=35)
    requests = foi_requests(store, services, now=late)
    requests.ingest_inbox()

    with caplog.at_level(logging.ERROR):
        requests.report_open_problems()

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [getattr(record, "error_kind", None) for record in errors] == [
        "foi: invalid export for abc123",
        "foi: no reply to abc123",
    ]


def test_a_mail_dry_run_is_a_dry_run_that_saves_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a database a real run would stop: MAIL_DRY_RUN alone makes it a dry run, which records nothing."""
    saved: dict[str, bytes] = {}
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.setattr(foi.storage, "list_uris", lambda uri: iter(()))
    monkeypatch.setattr(foi.mail.storage, "upload_bytes", lambda data, uri, content_type: saved.__setitem__(uri, data))
    # The run's clock is the real one.
    today = datetime.date.today()
    monkeypatch.setattr(foi, "current_coverage", lambda gtfs: (today, today + datetime.timedelta(days=30)))

    foi.run_foi(gtfs=None, dry_run=False)

    [raw] = saved.values()
    assert b"To: bkv@bkv.hu" in raw
    assert b"Bcc: owner@example.com" in raw
