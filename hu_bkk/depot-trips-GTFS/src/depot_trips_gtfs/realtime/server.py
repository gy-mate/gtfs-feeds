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

from depot_trips_gtfs.outage import FeedDownError, problem_of
from depot_trips_gtfs.realtime.futar import FutarError, FutarVehicles
from depot_trips_gtfs.realtime.geometry import LastStopChoice
from depot_trips_gtfs.realtime.predict import (
    IndexChain,
    NextTrip,
    OperatorVehicle,
    PassedStop,
    Predictor,
    read_operator_feeds,
)

logger = logging.getLogger(__name__)

STALE_AFTER_SECONDS = 60
CACHE_CONTROL = "public, max-age=5"
# What new TripUpdates are made from: TripUpdates, and either of the other two.
OPERATOR_FEEDS = ("TripUpdates", "VehiclePositions", "Futár")


class ChainSource(Protocol):
    def version(self) -> str:
        """Changes whenever the chains do."""
        ...

    def chains(self, first: datetime.date, last: datetime.date) -> list[IndexChain]:
        """The chains of the service days from first to last."""
        ...

    def next_trips(self, first: datetime.date, last: datetime.date) -> dict[datetime.date, list[NextTrip]]:
        """What the trams go on with after the operator's trips to the termini whose last stop is chosen live, on the
        service days from first to last."""
        ...


class PassedStopsStore(Protocol):
    def load(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], dict[int, int]]:
        """The passed stops of the service days from first to last: (day, trip_id) → stop index → Unix time."""
        ...

    def used_last_stops(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], str]:
        """The stops the runs whose last stop is chosen live really ended at: (day, trip_id) → stop_id."""
        ...

    def shown_last_stops(self, first: datetime.date, last: datetime.date) -> dict[tuple[datetime.date, str], str]:
        """The stops shown last for such runs that ended before their vehicle was seen there, likewise."""
        ...

    def record(self, stops: Sequence[PassedStop]) -> None:
        """Keeps the stops' first measurement, and the stop shown last and the one really used, once they are known."""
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
    # The termini whose stop is chosen by where the trams there stand.
    last_stop_choices: tuple[LastStopChoice, ...] = ()


class OperatorFeedsDownError(FeedDownError):
    """TripUpdates, or every source of vehicle positions, can't be read, so no new TripUpdates can be made."""

    def __init__(self, problems: dict[str, str]) -> None:
        """problems: why each of the operator's feeds that is down can't be read."""
        subject = (
            "All BKK realtime feeds down" if len(problems) == len(OPERATOR_FEEDS) else f"No BKK {' & '.join(problems)}"
        )
        named = [f"{feed} ({problem})" for feed, problem in problems.items()]
        listed = " and ".join(filter(None, (", ".join(named[:-1]), named[-1])))
        super().__init__(subject, f"BKK's {listed} can't be read.")
        self.problems = problems


class FeedState:
    def __init__(self, config: RealtimeConfig) -> None:
        self.config = config
        self.predictor: Predictor | None = None
        self.futar = (
            FutarVehicles(config.futar_vehicles_url, config.futar_key, config.refresh_seconds)
            if config.futar_vehicles_url and config.futar_key
            else None
        )
        # Why each of the operator's feeds couldn't be read last time, while it can't be.
        self.problems: dict[str, str] = {}
        # The chains' version and the service day they were loaded around.
        self.index_version: tuple[str, datetime.date] | None = None
        self.index_checked = 0.0
        # Yesterday's and today's passed stops; the store's older days are pruned by `BKV prune-passed-stops`.
        self.passed: dict[tuple[datetime.date, str], dict[int, int]] = {}
        # Of the same days, the stops the runs whose last stop is chosen live really ended at.
        self.used_last_stops: dict[tuple[datetime.date, str], str] = {}
        # And those the updates showed last; the store has them for the runs that ended before their tram was seen.
        self.shown_last_stops: dict[tuple[datetime.date, str], str] = {}
        self.feed = b""
        self.feed_text = ""
        self.updated = 0.0
        self.updated_at: datetime.datetime | None = None
        self.started = time.monotonic()
        self.started_at = self._now()

    async def refresh_forever(self) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            while True:
                started = time.monotonic()
                try:
                    await self.refresh(client)
                except OperatorFeedsDownError as outage:
                    self._report(outage)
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
            self._gtfs_realtime(client, "TripUpdates", self.config.trip_updates_url),
            self._gtfs_realtime(client, "VehiclePositions", self.config.vehicle_positions_url),
            self._futar_vehicles(client),
        )
        if trip_updates is None or (vehicle_positions is None and futar_vehicles is None):
            raise OperatorFeedsDownError(
                {feed: self.problems[feed] for feed in OPERATOR_FEEDS if feed in self.problems}
            )

        operator = read_operator_feeds(trip_updates, vehicle_positions, futar_vehicles or ())
        assert self.predictor is not None
        refresh = self.predictor.trip_updates(
            operator, int(time.time()), self.passed, self.used_last_stops, self.shown_last_stops
        )
        self.shown_last_stops |= refresh.shown_last_stops
        for stop in refresh.newly_passed:
            run = (stop.service_date, stop.trip_id)
            self.passed.setdefault(run, {})[stop.stop_index] = stop.passed_at
            if stop.used_stop_id is not None:
                self.used_last_stops[run] = stop.used_stop_id
        await asyncio.to_thread(self._keep_passed_stops, refresh.newly_passed)

        self.feed = refresh.message.SerializeToString()
        self.feed_text = text_format.MessageToString(refresh.message, as_utf8=True)
        self.updated = time.monotonic()
        self.updated_at = self._now()

    def _report(self, outage: OperatorFeedsDownError) -> None:
        """An error once the TripUpdates served are stale, which takes them offline (/healthz). A shorter outage is only
        logged, by _feed_state. One outage is one error, whichever feeds it takes with it."""
        if time.monotonic() - (self.updated or self.started) <= STALE_AFTER_SECONDS:
            return

        last_made = (
            f"were last made at {self.updated_at:%H:%M:%S}"
            if self.updated_at is not None
            else f"haven't been made since the app started at {self.started_at:%H:%M:%S}"
        )
        back = "feed is" if len(outage.problems) == 1 else "feeds are"
        logger.error(
            "%s",
            f"{outage} Without them, the depot trips have no realtime updates: our TripUpdates {last_made}, and answer "
            f"HTTP 503 until BKK's {back} back.",
            extra={"error_kind": "realtime | BKK's feeds are down", "mail_subject": outage.subject},
        )

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now(ZoneInfo(self.config.timezone))

    async def _gtfs_realtime(self, client: httpx.AsyncClient, feed: str, url: str) -> bytes | None:
        """One of the operator's GTFS-RT feeds, or None while it can't be read."""
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as error:
            self._feed_state(feed, problem_of(error))

            return None

        self._feed_state(feed, None)

        return response.content

    async def _futar_vehicles(self, client: httpx.AsyncClient) -> list[OperatorVehicle] | None:
        """Futár's trams, or None while Futár can't be read, is backed off from, or isn't configured."""
        if self.futar is None or self.futar.waiting(time.monotonic()):
            return None

        try:
            vehicles = await self.futar.fetch(client, time.monotonic())
        except FutarError as error:
            self._feed_state("Futár", str(error))

            return None

        self._feed_state("Futár", None)

        return vehicles

    def _feed_state(self, feed: str, problem: str | None) -> None:
        """Keeps why a feed can't be read, and logs it going down or coming back, once each time."""
        if problem is None:
            if self.problems.pop(feed, None) is not None:
                logger.info("%s can be read again", feed)

            return

        if feed not in self.problems:
            logger.warning("%s can't be read (%s)", feed, problem)
        self.problems[feed] = problem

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
            next_trips = self.config.chain_source.next_trips(today - one_day, today + one_day)
            store = self.config.passed_stops
            stored = store.load(today - one_day, today) if store is not None else {}
            stored_used = store.used_last_stops(today - one_day, today) if store is not None else {}
            stored_shown = store.shown_last_stops(today - one_day, today) if store is not None else {}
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
        self.passed = _from_day(self.passed, today - one_day)
        for key, stops in stored.items():
            self.passed[key] = {**stops, **self.passed.get(key, {})}
        self.used_last_stops = stored_used | _from_day(self.used_last_stops, today - one_day)
        self.shown_last_stops = stored_shown | _from_day(self.shown_last_stops, today - one_day)
        self.predictor = Predictor(chains, self.config.timezone, next_trips, self.config.last_stop_choices)
        self.index_version = version
        logger.info("Loaded the depot trips' chains %s (%d chains)", version[0], len(chains))


def _from_day[T](runs: dict[tuple[datetime.date, str], T], first: datetime.date) -> dict[tuple[datetime.date, str], T]:
    """What is kept of the runs of the service days from `first` on."""
    return {run: kept for run, kept in runs.items() if run[0] >= first}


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
