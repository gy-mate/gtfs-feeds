"""Feeds of others being down: expected now and then, so reported in plain words, without a traceback."""

import contextlib
from collections.abc import Generator

import httpx


class FeedDownError(Exception):
    """A feed the app needs can't be read. Its message is a sentence saying which one and why; `subject` names the feed
    for a mail's subject."""

    def __init__(self, subject: str, message: str) -> None:
        super().__init__(message)
        self.subject = subject


def problem_of(error: httpx.HTTPError) -> str:
    """Why a feed can't be read, e.g. "HTTP 503" or "ReadTimeout". httpx's own messages name its address, which may hold
    an API key."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"

    return type(error).__name__


@contextlib.contextmanager
def reading_bkk_schedule_feed() -> Generator[None]:
    """Whatever keeps BKK's Schedule feed from being read over HTTP becomes a FeedDownError."""
    try:
        yield
    except httpx.HTTPError as error:
        raise FeedDownError(
            "No BKK Schedule feed", f"BKK's Schedule feed can't be read ({problem_of(error)})."
        ) from None
