"""Serves the depot trips' TripUpdates, refreshed every few seconds from the operator's realtime feeds."""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import boto3
import httpx
import uvicorn
from google.protobuf import text_format
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from depot_trips_gtfs.realtime.predict import Predictor, parse_index, read_operator_feeds

logger = logging.getLogger(__name__)

STALE_AFTER_SECONDS = 60
CACHE_CONTROL = "public, max-age=5"


@dataclass(frozen=True)
class RealtimeConfig:
    trip_updates_url: str
    vehicle_positions_url: str
    index_location: str
    feed_paths: tuple[str, ...]
    timezone: str
    refresh_seconds: int = 10
    index_check_seconds: int = 300


class FeedState:
    def __init__(self, config: RealtimeConfig) -> None:
        self.config = config
        self.predictor: Predictor | None = None
        self.index_version: str | None = None
        self.index_checked = 0.0
        self.feed = b""
        self.feed_text = ""
        self.updated = 0.0

    async def refresh_forever(self) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            while True:
                started = time.monotonic()
                try:
                    await self.refresh(client)
                except Exception:
                    logger.exception("Refreshing the TripUpdates failed; serving the previous ones")
                await asyncio.sleep(max(0.0, self.config.refresh_seconds - (time.monotonic() - started)))

    async def refresh(self, client: httpx.AsyncClient) -> None:
        if time.monotonic() - self.index_checked >= self.config.index_check_seconds or self.predictor is None:
            await asyncio.to_thread(self._reload_index_if_changed)

        trip_updates, vehicle_positions = await asyncio.gather(
            client.get(self.config.trip_updates_url), client.get(self.config.vehicle_positions_url)
        )
        trip_updates.raise_for_status()
        vehicle_positions.raise_for_status()

        operator = read_operator_feeds(trip_updates.content, vehicle_positions.content)
        assert self.predictor is not None
        message = self.predictor.trip_updates(operator, int(time.time()))

        self.feed = message.SerializeToString()
        self.feed_text = text_format.MessageToString(message, as_utf8=True)
        self.updated = time.monotonic()

    def _reload_index_if_changed(self) -> None:
        self.index_checked = time.monotonic()
        version, index = _read_index(self.config.index_location, self.index_version)
        if index is None:
            return

        self.predictor = Predictor(parse_index(index), self.config.timezone)
        self.index_version = version
        logger.info("Loaded the depot trips index %s (%d chains)", version, len(self.predictor.chains))


def _read_index(location: str, known_version: str | None) -> tuple[str | None, dict | None]:
    """The index and its version (S3 ETag or file mtime), or no index when the known version is still current."""
    if location.startswith("s3://"):
        parsed = urlparse(location)
        s3 = boto3.client("s3")
        bucket, key = parsed.netloc, parsed.path.lstrip("/")
        version = s3.head_object(Bucket=bucket, Key=key)["ETag"]
        if version == known_version:
            return version, None

        return version, json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())

    path = Path(location)
    version = str(path.stat().st_mtime_ns)
    if version == known_version:
        return version, None

    return version, json.loads(path.read_text(encoding="utf-8"))


def create_app(config: RealtimeConfig) -> Starlette:
    state = FeedState(config)

    async def feed(request: Request) -> Response:
        if not state.feed and not state.updated:
            return PlainTextResponse("The first TripUpdates are still being made.", status_code=503)

        if request.query_params.get("format") == "text":
            return PlainTextResponse(state.feed_text, headers={"Cache-Control": CACHE_CONTROL})

        return Response(state.feed, media_type="application/x-protobuf", headers={"Cache-Control": CACHE_CONTROL})

    async def health(_: Request) -> Response:
        age = time.monotonic() - state.updated if state.updated else None
        if age is None or age > STALE_AFTER_SECONDS:
            return PlainTextResponse(f"TripUpdates are stale (last made {age and round(age)} s ago)", status_code=503)

        return PlainTextResponse(f"ok, made {round(age)} s ago")

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        task = asyncio.create_task(state.refresh_forever())
        try:
            yield
        finally:
            task.cancel()

    routes = [Route(path, feed) for path in config.feed_paths] + [Route("/healthz", health)]

    return Starlette(routes=routes, lifespan=lifespan)


def serve(config: RealtimeConfig, host: str, port: int) -> None:
    uvicorn.run(create_app(config), host=host, port=port, log_level="info", proxy_headers=True)


async def make_once(config: RealtimeConfig) -> bytes:
    """One TripUpdates feed, for trying the predictions out without serving them."""
    state = FeedState(config)
    async with httpx.AsyncClient(timeout=20) as client:
        await state.refresh(client)

    return state.feed
