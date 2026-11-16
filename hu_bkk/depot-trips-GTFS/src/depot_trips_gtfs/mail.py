"""Mail through Amazon SES, which sends and receives for the app's own subdomain."""

import datetime
from collections.abc import Callable
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses

import boto3

SES_REGION = "eu-central-1"
MAIL_DOMAIN = "bkv.gy-mate.hu"
OWNER_ADDRESS = "owner@example.com"
FORWARDER = Address("depot-trips-GTFS", "forwarder", MAIL_DOMAIN)

type Sender = Callable[[EmailMessage], str]


def send(message: EmailMessage) -> str:
    """Send through SES and return its MessageId. Bcc recipients get the mail without seeing the Bcc header."""
    recipients = {
        field: [address for _, address in getaddresses(message.get_all(header, []))]
        for field, header in (("ToAddresses", "To"), ("CcAddresses", "Cc"), ("BccAddresses", "Bcc"))
    }
    del message["Bcc"]
    response = boto3.client("sesv2", region_name=SES_REGION).send_email(
        Destination={field: addresses for field, addresses in recipients.items() if addresses},
        Content={"Raw": {"Data": message.as_bytes()}},
    )

    return response["MessageId"]


def message_id_header(ses_message_id: str) -> str:
    """The Message-ID header SES gives the mail it sends, for replies' In-Reply-To and References."""
    return f"<{ses_message_id}@{SES_REGION}.amazonses.com>"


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
    message = new_message(FORWARDER, OWNER_ADDRESS, f"Fwd: {original.get('Subject', '')}", "\n".join(lines))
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
