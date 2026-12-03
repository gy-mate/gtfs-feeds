"""Mail through Amazon SES, which sends and receives for the app's own subdomain (MAIL_DOMAIN)."""

import datetime
import logging
import os
import re
import unicodedata
import uuid
from collections.abc import Callable
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses

import boto3

from depot_trips_gtfs import storage

logger = logging.getLogger(__name__)

APP_NAME = "depot-trips-GTFS"
SLUG_LENGTH = 60

type Sender = Callable[[EmailMessage], str]


def mail_domain() -> str:
    return os.environ["MAIL_DOMAIN"]


def owner_address() -> str:
    """Where copies of the FOI requests and every received mail go."""
    return os.environ["MAIL_OWNER"]


def app_address(local_part: str) -> Address:
    return Address(APP_NAME, local_part, mail_domain())


def is_dry_run() -> bool:
    """Whether MAIL_DRY_RUN (true or false) holds mail back: saved for review instead of sent."""
    value = os.environ["MAIL_DRY_RUN"]
    if value not in ("true", "false"):
        raise ValueError(f"MAIL_DRY_RUN must be true or false, not {value!r}")

    return value == "true"


def slug(subject: str) -> str:
    """The subject as a short ASCII file-name part, e.g. kocsiszini-menetek-rendje-2026-12-03-2027-01-01."""
    ascii_subject = unicodedata.normalize("NFKD", subject).encode("ascii", "ignore").decode().lower()

    return re.sub(r"[^a-z0-9]+", "-", ascii_subject).strip("-")[:SLUG_LENGTH] or "no-subject"


def eml_name(message: EmailMessage, moment: datetime.datetime | None = None) -> str:
    """`<UTC time>-<subject slug>.eml`, the name a saved mail gets, so saved mails sort by when they were saved."""
    moment = moment or datetime.datetime.now(datetime.UTC)

    return f"{moment.astimezone(datetime.UTC):%Y%m%dT%H%M%S%fZ}-{slug(str(message.get('Subject', '')))}.eml"


def save_dry_run(message: EmailMessage) -> str:
    """Save the mail as a complete .eml, Bcc header included, under MAIL_DRY_RUN_PREFIX in the private bucket, to be
    opened and checked; log where."""
    uri = f"s3://{os.environ['PRIVATE_BUCKET']}/{os.environ['MAIL_DRY_RUN_PREFIX']}{eml_name(message)}"

    storage.upload_bytes(message.as_bytes(), uri, "message/rfc822")
    logger.info('Dry run: saved the mail to %s "%s" as %s', message.get("To"), message.get("Subject"), uri)

    return f"dry-run-{uuid.uuid4()}"


def send(message: EmailMessage) -> str:
    """Send through SES and return its MessageId. Bcc recipients get the mail without seeing the Bcc header.

    With MAIL_DRY_RUN set, nothing is sent: the mail is saved instead (`save_dry_run`)."""
    if is_dry_run():
        return save_dry_run(message)

    recipients = {
        field: [address for _, address in getaddresses(message.get_all(header, []))]
        for field, header in (("ToAddresses", "To"), ("CcAddresses", "Cc"), ("BccAddresses", "Bcc"))
    }
    del message["Bcc"]
    response = boto3.client("sesv2", region_name=os.environ["AWS_DEFAULT_REGION"]).send_email(
        Destination={field: addresses for field, addresses in recipients.items() if addresses},
        Content={"Raw": {"Data": message.as_bytes()}},
    )

    return response["MessageId"]


def message_id_header(ses_message_id: str) -> str:
    """The Message-ID header SES gives the mail it sends, for replies' In-Reply-To and References."""
    return f"<{ses_message_id}@{os.environ['AWS_DEFAULT_REGION']}.amazonses.com>"


def new_message(sender: Address, to: str | Address, subject: str, text: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message.set_content(text)

    return message


def parse(raw: bytes) -> EmailMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert isinstance(message, EmailMessage)

    return message


def forwarded(raw: bytes, recipient: str | None, note: str) -> EmailMessage:
    """A copy of a received mail for the owner: a short note, and the original attached whole."""
    original = parse(raw)
    sent = original.get("Date", "")
    lines = [
        f"Received for: {recipient or 'unknown'}",
        f"From: {original.get('From', '')}",
        f"Sent: {sent}",
        f"SES verdicts: spam {original.get('X-SES-Spam-Verdict', '?')}, virus {original.get('X-SES-Virus-Verdict', '?')}",
        "",
        note,
    ]
    message = new_message(
        app_address("forwarder"), owner_address(), f"Fwd: {original.get('Subject', '')}", "\n".join(lines)
    )
    if original.get("From"):
        message["Reply-To"] = original["From"]
    message.add_attachment(original)

    return message


def addresses_of(message: EmailMessage, domain: str) -> list[str]:
    """Addresses at `domain` the mail was for: its To, Cc and delivery headers, then SES's Received lines."""
    headers = [value for name in ("To", "Cc", "Delivered-To", "X-Original-To") for value in message.get_all(name, [])]
    found = [address.lower() for _, address in getaddresses(headers) if address.lower().endswith(f"@{domain}")]

    for received in message.get_all("Received", []):
        _, _, after_for = str(received).partition(" for ")
        candidate = after_for.strip().split(";")[0].strip(" <>").lower()
        if candidate.endswith(f"@{domain}"):
            found.append(candidate)

    return list(dict.fromkeys(found))


def received_at(message: EmailMessage, fallback: datetime.datetime) -> datetime.datetime:
    date = message.get("Date")
    parsed = getattr(date, "datetime", None) if date is not None else None

    return parsed if isinstance(parsed, datetime.datetime) and parsed.tzinfo else fallback
