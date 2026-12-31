"""Reads OpenStreetMap from the Overpass servers in OVERPASS_URLS, as it is now or as it was at a past date: each server
is asked only when those before it didn't answer."""

import datetime
import logging
import os
import time
import urllib.parse

import httpx

from depot_trips_gtfs.outage import FeedDownError

logger = logging.getLogger(__name__)

USER_AGENT = "depot-trips-gtfs (https://github.com/gy-mate/gtfs-feeds)"

# How long a server may work on a query, and how long to wait for its answer. Three rounds over four servers stay well
# within the build job's half hour.
SERVER_SECONDS = 50
ANSWER_TIMEOUT = httpx.Timeout(60, connect=10)
# The waits before asking all servers again.
ROUND_WAITS_SECONDS = (30, 120)
# Servers follow OSM's edits a few minutes late. One farther behind the date asked for doesn't know that date yet.
MOST_BEHIND = datetime.timedelta(days=1)
# Asks for the ID of Budapest's boundary only.
SMALL_QUERY = "relation(37244);out ids;"


class OverpassError(FeedDownError):
    """No Overpass server answered. Names the servers by their hosts only: an address may hold an API key."""

    def __init__(self, reasons: dict[str, str]) -> None:
        named = ", ".join(f"{host} ({reason})" for host, reason in reasons.items())
        super().__init__("No Overpass server", f"No Overpass server answered: {named}.")


class _UnusableAnswerError(Exception):
    """Why one server's answer can't be used, without its address."""


class _RefusedError(_UnusableAnswerError):
    """The server turned the request away: its API key is wrong, expired or revoked."""


def ask(statements: str, as_of: datetime.datetime | None = None) -> list[dict]:
    """The OSM elements a query's statements output, as they were at a date (default: now). An answer without any counts
    as none: a server may have lost its areas."""
    settings = f"[out:json][timeout:{SERVER_SECONDS}]"
    if as_of is not None:
        settings += f'[date:"{as_of.astimezone(datetime.UTC):%Y-%m-%dT%H:%M:%SZ}"]'
    query = f"{settings};{statements}"

    servers = _servers()
    reasons: dict[str, str] = {}
    for wait_seconds in (*ROUND_WAITS_SECONDS, None):
        for host, url in servers:
            try:
                elements = _ask_server(url, query, as_of)
            except _UnusableAnswerError as error:
                reasons[host] = str(error)
                logger.warning("Overpass at %s didn't answer: %s", host, error)
                continue

            logger.info("Read %d OSM elements from Overpass at %s", len(elements), host)

            return elements

        if wait_seconds is not None:
            logger.warning("No Overpass server answered; asking them again in %d s", wait_seconds)
            time.sleep(wait_seconds)

    raise OverpassError(reasons)


def use_key() -> None:
    """Ask the servers that need the API key for next to nothing: a key expires when it isn't used for a while, and
    `ask` only gets to them when the others fail. A refused key is an error; a server that doesn't answer isn't."""
    servers = _servers(with_key_only=True)
    if not servers:
        logger.info("No Overpass server with an API key to use")

    for host, url in servers:
        _use_key_at(host, url)


def _use_key_at(host: str, url: str) -> None:
    for wait_seconds in (*ROUND_WAITS_SECONDS, None):
        try:
            _ask_server(url, f"[out:json][timeout:{SERVER_SECONDS}];{SMALL_QUERY}", None)
        except _RefusedError as error:
            logger.error(
                "Overpass at %s refuses the API key (%s): create a new one, see the README",
                host,
                error,
                extra={"mail_subject": "Overpass key refused, renew it"},
            )

            return
        except _UnusableAnswerError as error:
            logger.warning("Overpass at %s didn't answer: %s", host, error)
        else:
            logger.info("Overpass at %s accepts the API key", host)

            return

        if wait_seconds is not None:
            time.sleep(wait_seconds)

    logger.warning("The API key of Overpass at %s wasn't used this time", host)


def _servers(with_key_only: bool = False) -> list[tuple[str, str]]:
    """Each server's host and the address it takes queries at, in the order to ask them. Those that need the API key are
    left out while it is empty."""
    key = os.environ["FAIRWAYMAPPER_API_KEY"]
    servers = []
    for address in os.environ["OVERPASS_URLS"].split():
        needs_key = "{key}" in address
        if (needs_key and not key) or (with_key_only and not needs_key):
            continue

        url = address.replace("{key}", urllib.parse.quote(key, safe="")).rstrip("/") + "/interpreter"
        servers.append((urllib.parse.urlsplit(url).hostname or "", url))

    return servers


def _ask_server(url: str, query: str, as_of: datetime.datetime | None) -> list[dict]:
    try:
        response = httpx.post(url, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=ANSWER_TIMEOUT)
    except httpx.HTTPError as error:
        # Its message may hold the address.
        raise _UnusableAnswerError(type(error).__name__) from None

    if response.status_code in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
        raise _RefusedError(f"HTTP {response.status_code}")

    if response.status_code != httpx.codes.OK:
        raise _UnusableAnswerError(f"HTTP {response.status_code}")

    try:
        answer = response.json()
        elements = answer["elements"]
        data_from = datetime.datetime.fromisoformat(answer["osm3s"]["timestamp_osm_base"])
    except ValueError, KeyError, TypeError:
        raise _UnusableAnswerError("not an Overpass answer in JSON") from None

    # Overpass reports a query it gave up halfway with a remark, beside what it had found until then.
    if answer.get("remark"):
        raise _UnusableAnswerError(f"unfinished: {answer['remark']}")

    if as_of is not None and data_from < as_of - MOST_BEHIND:
        raise _UnusableAnswerError(f"its data is of {data_from:%Y-%m-%d %H:%M} UTC, older than the date asked for")

    if not elements:
        raise _UnusableAnswerError("it found nothing")

    return elements
