from email.headerregistry import Address

import pytest

from depot_trips_gtfs import mail


class FakeSes:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send_email(self, **request: dict) -> dict:
        self.calls.append(request)

        return {"MessageId": "0107019a-example"}


def test_bcc_recipients_get_the_mail_without_seeing_the_bcc_header(monkeypatch: pytest.MonkeyPatch) -> None:
    ses = FakeSes()
    monkeypatch.setattr(mail.boto3, "client", lambda service, region_name: ses)
    message = mail.new_message(Address("Gyöngyösi Máté", "abc123", mail.MAIL_DOMAIN), "bkv@bkv.hu", "Tárgy", "Szöveg")
    message["Bcc"] = mail.OWNER_ADDRESS

    assert mail.send(message) == "0107019a-example"

    request = ses.calls[0]
    assert request["Destination"] == {"ToAddresses": ["bkv@bkv.hu"], "BccAddresses": ["owner@example.com"]}
    raw = request["Content"]["Raw"]["Data"]
    assert b"owner@example.com" not in raw
    assert b"abc123@bkv.gy-mate.hu" in raw


def test_replies_refer_to_the_message_id_ses_gives_its_mail() -> None:
    assert mail.message_id_header("0107019a-example") == "<0107019a-example@eu-central-1.amazonses.com>"
