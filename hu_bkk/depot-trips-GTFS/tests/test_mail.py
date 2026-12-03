from email.headerregistry import Address
from email.message import EmailMessage

import pytest

from depot_trips_gtfs import mail


class FakeSes:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send_email(self, **request: dict) -> dict:
        self.calls.append(request)

        return {"MessageId": "0107019a-example"}


def request_with_copy() -> EmailMessage:
    message = mail.new_message(Address("Example Name", "abc123", mail.mail_domain()), "bkv@bkv.hu", "Tárgy", "Szöveg")
    message["Bcc"] = mail.owner_address()

    return message


def test_a_dry_run_saves_the_whole_mail_instead_of_sending_it(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: dict[str, bytes] = {}
    monkeypatch.setattr(mail.boto3, "client", lambda *_, **__: pytest.fail("a dry run must not reach SES"))
    monkeypatch.setattr(mail.storage, "upload_bytes", lambda data, uri, content_type: saved.__setitem__(uri, data))

    message_id = mail.send(request_with_copy())

    [(uri, raw)] = saved.items()
    assert message_id.startswith("dry-run-")
    assert uri.startswith("s3://example-private-bucket/example/mail-dry-run/")
    assert uri.endswith("-targy.eml")
    assert b"Bcc: owner@example.com" in raw
    assert b"abc123@bkv.gy-mate.hu" in raw


def test_dry_run_must_be_true_or_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL_DRY_RUN", "maybe")

    with pytest.raises(ValueError, match="MAIL_DRY_RUN"):
        mail.is_dry_run()


def test_bcc_recipients_get_the_mail_without_seeing_the_bcc_header(monkeypatch: pytest.MonkeyPatch) -> None:
    ses = FakeSes()
    monkeypatch.setenv("MAIL_DRY_RUN", "false")
    monkeypatch.setattr(mail.boto3, "client", lambda service, region_name: ses)

    assert mail.send(request_with_copy()) == "0107019a-example"

    request = ses.calls[0]
    assert request["Destination"] == {"ToAddresses": ["bkv@bkv.hu"], "BccAddresses": ["owner@example.com"]}
    raw = request["Content"]["Raw"]["Data"]
    assert b"owner@example.com" not in raw
    assert b"abc123@bkv.gy-mate.hu" in raw


def test_replies_refer_to_the_message_id_ses_gives_its_mail() -> None:
    assert mail.message_id_header("0107019a-example") == "<0107019a-example@eu-central-1.amazonses.com>"
