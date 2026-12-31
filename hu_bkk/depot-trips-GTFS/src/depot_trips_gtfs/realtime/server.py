"""Serves the depot trips' TripUpdates, refreshed every few seconds from the operator's realtime feeds."""

import asyncio
import contextlib
import datetime
import logging
import time
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx
import uvicorn
from google.protobuf import text_format
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from depot_trips_gtfs.realtime.futar import FutarError, FutarVehicles
from depot_trips_gtfs.realtime.predict import IndexChain, OperatorVehicle, PassedStop, Predictor, read_operator_feeds

logger = logging.getLogger(__name__)

STALE_AFTER_SECONDS = 60
CACHE_CONTROL = "public, max-age=5"


class ChainSource(Protocol):
    def version(self) -> str:
        """Changes whenever the chains do."""
        ...

    def chains(self, first: datetime.date, last: datetime.date) -> list[IndexChain]:
        """The chains of the service days from first to last."""
        ...


class PassedStopsStore(Protocol):
    def load(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], dict[int, int]]:
        """The passed stops of the service days from first to last: (day, trip_id) → stop index → Unix time."""
        ...

    def record(self, stops: Sequence[PassedStop]) -> None:
        """Keeps the stops' first measurement."""
        ...


@dataclass(frozen=True)
class RealtimeConfig:
    trip_updates_url: str
    vehicle_positions_url: str
    chain_source: ChainSource
    feed_paths: tuple[str, ...]
    timezone: str
    refresh_seconds: int = 5
    index_check_seconds: int = 300
    # Where passed stops outlive a restart; without one, they are kept in memory only.
    passed_stops: PassedStopsStore | None = None
    # Futár's vehicles-for-location and the key to read it with; without them, VehiclePositions alone places vehicles.
    futar_vehicles_url: str | None = None
    futar_key: str | None = None


class FeedState:
    def __init__(self, config: RealtimeConfig) -> None:
        self.config = config
        self.predictor: Predictor | None = None
        self.futar = (
            FutarVehicles(config.futar_vehicles_url, config.futar_key, config.refresh_seconds)
            if config.futar_vehicles_url and config.futar_key
            else None
        )
        # Which position sources could be read last time, so a source going down or coming back is logged once.
        self.sources_up = {"VehiclePositions": True, "Futár": True}
        # The chains' version and the service day they were loaded around.
        self.index_version: tuple[str, datetime.date] | None = None
        self.index_checked = 0.0
        # Yesterday's and today's passed stops; the store's older days are pruned by `BKV prune-passed-stops`.
        self.passed: dict[tuple[datetime.date, str], dict[int, int]] = {}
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
                    logger.exception(
                        "Refreshing the TripUpdates failed; serving the previous ones",
                        extra={"mail_subject": "Refreshing TripUpdates failed"},
                    )
                await asyncio.sleep(max(0.0, self.config.refresh_seconds - (time.monotonic() - started)))

    async def refresh(self, client: httpx.AsyncClient) -> None:
        if time.monotonic() - self.index_checked >= self.config.index_check_seconds or self.predictor is None:
            await asyncio.to_thread(self._reload_index_if_changed)

        trip_updates, vehicle_positions, futar_vehicles = await asyncio.gather(
            client.get(self.config.trip_updates_url), self._vehicle_positions(client), self._futar_vehicles(client)
        )
        trip_updates.raise_for_status()
        if vehicle_positions is None and futar_vehicles is None:
            raise RuntimeError("Neither VehiclePositions nor Futár could be read: no vehicle can be placed")

        operator = read_operator_feeds(trip_updates.content, vehicle_positions, futar_vehicles or ())
        assert self.predictor is not None
        refresh = self.predictor.trip_updates(operator, int(time.time()), self.passed)
        for stop in refresh.newly_passed:
            self.passed.setdefault((stop.service_date, stop.trip_id), {})[stop.stop_index] = stop.passed_at
        await asyncio.to_thread(self._keep_passed_stops, refresh.newly_passed)

        self.feed = refresh.message.SerializeToString()
        self.feed_text = text_format.MessageToString(refresh.message, as_utf8=True)
        self.updated = time.monotonic()

    async def _vehicle_positions(self, client: httpx.AsyncClient) -> bytes | None:
        """GTFS-RT's VehiclePositions, or None while they can't be read."""
        try:
            response = await client.get(self.config.vehicle_positions_url)
            response.raise_for_status()
        except httpx.HTTPError as error:
            self._source_state("VehiclePositions", f"{type(error).__name__}")

            return None

        self._source_state("VehiclePositions", None)

        return response.content

    async def _futar_vehicles(self, client: httpx.AsyncClient) -> list[OperatorVehicle] | None:
        """Futár's trams, or None while Futár can't be read, is backed off from, or isn't configured."""
        if self.futar is None or self.futar.waiting(time.monotonic()):
            return None

        try:
            vehicles = await self.futar.fetch(client, time.monotonic())
        except FutarError as error:
            self._source_state("Futár", str(error))

            return None

        self._source_state("Futár", None)

        return vehicles

    def _source_state(self, source: str, problem: str | None) -> None:
        """Logs a position source going down or coming back, once each time."""
        up = problem is None
        if up != self.sources_up[source]:
            if up:
                logger.info("%s can be read again", source)
            else:
                logger.warning("%s can't be read (%s); placing vehicles without it", source, problem)
        self.sources_up[source] = up

    def _keep_passed_stops(self, newly_passed: list[PassedStop]) -> None:
        """Writes the newly passed stops to the store; while it can't be written, they stay in memory only."""
        store = self.config.passed_stops
        if store is None:
            return

        try:
            store.record(newly_passed)
        except Exception:
            logger.exception(
                "Keeping the passed stops in the database failed; they stay in memory",
                extra={"mail_subject": "Passed stops can't be saved"},
            )

    def _reload_index_if_changed(self) -> None:
        """Load yesterday's to tomorrow's chains when they changed or the day did; while the source can't be read,
        keep predicting with the chains already loaded."""
        self.index_checked = time.monotonic()
        today = datetime.datetime.now(ZoneInfo(self.config.timezone)).date()
        try:
            version = (self.config.chain_source.version(), today)
            if version == self.index_version:
                return

            one_day = datetime.timedelta(days=1)
            chains = self.config.chain_source.chains(today - one_day, today + one_day)
            store = self.config.passed_stops
            stored = store.load(today - one_day, today) if store is not None else {}
        except Exception:
            if self.predictor is None:
                raise

            logger.exception(
                "Reading the depot trips' chains failed; predicting with the ones loaded before",
                extra={"mail_subject": "Depot trips can't be read"},
            )

            return

        # Only yesterday's and today's runs are predicted or listed: older days are forgotten. What the store holds
        # joins what this process measured; a stop's first time stands.
        self.passed = {key: stops for key, stops in self.passed.items() if key[0] >= today - one_day}
        for key, stops in stored.items():
            self.passed[key] = {**stops, **self.passed.get(key, {})}
        self.predictor = Predictor(chains, self.config.timezone)
        self.index_version = version
        logger.info("Loaded the depot trips' chains %s (%d chains)", version[0], len(chains))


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
