"""Futár, BKK's own realtime API: the positions of every tram over the network, those without a trip included, which
GTFS-RT's VehiclePositions mostly leaves out (https://opendata.bkk.hu/docs/futar-openapi.yaml).

Futár refuses the whole city in one request (status LIMIT_EXCEEDED: too many vehicles), so the network's extent is
read in tiles, and a tile that gets LIMIT_EXCEEDED is split in 4 for the following reads. Each vehicle reports every
16 s at the median (measured 2026-12-09).
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx

from depot_trips_gtfs.outage import problem_of
from depot_trips_gtfs.realtime.predict import OperatorVehicle

logger = logging.getLogger(__name__)

# (south, west, north, east): Budafok to Káposztásmegyer, Hűvösvölgy to Örs vezér tere and the Száva depot.
TRAM_EXTENT = (47.42, 18.95, 47.59, 19.17)
# A tile this small that still holds too many vehicles means Futár is limiting us, not the tile.
MIN_TILE_DEGREES = 0.01
MAX_BACKOFF_SECONDS = 300
# Futár's IDs are the GTFS ones prefixed with the agency.
ID_PREFIX = "BKK_"

type Tile = tuple[float, float, float, float]


class FutarError(Exception):
    """Futár couldn't be read this time; the message only says why, e.g. "HTTP 500"."""


class FutarRateLimited(FutarError):
    """Futár asked us to slow down."""


@dataclass
class FutarVehicles:
    """Reads Futár's trams, keeping the tiles that worked and backing off while Futár limits us."""

    url: str
    key: str
    interval_seconds: float
    tiles: list[Tile] = field(default_factory=lambda: split(TRAM_EXTENT))
    backoff_seconds: float = 0.0
    resume_at: float = 0.0

    def waiting(self, now: float) -> bool:
        return now < self.resume_at

    async def fetch(self, client: httpx.AsyncClient, now: float) -> list[OperatorVehicle]:
        """The trams Futár reports, deduplicated, the freshest report of each kept. `now` is a monotonic time."""
        try:
            vehicles = await self._read_tiles(client)
        except FutarRateLimited:
            self.backoff_seconds = min(MAX_BACKOFF_SECONDS, max(self.interval_seconds, self.backoff_seconds * 2))
            self.resume_at = now + self.backoff_seconds
            raise

        self.backoff_seconds = 0.0

        return trams(vehicles)

    async def _read_tiles(self, client: httpx.AsyncClient) -> list[dict]:
        vehicles: list[dict] = []
        used: list[Tile] = []
        pending = list(self.tiles)
        while pending:
            tile = pending.pop(0)
            tile_vehicles = await self._read_tile(client, tile)
            if tile_vehicles is None:
                if tile[2] - tile[0] < MIN_TILE_DEGREES:
                    raise FutarRateLimited("LIMIT_EXCEEDED on the smallest tile")

                logger.info("Futár: too many vehicles in tile %s; splitting it in 4", tile)
                pending = split(tile) + pending
                continue

            used.append(tile)
            vehicles += tile_vehicles

        self.tiles = used

        return vehicles

    async def _read_tile(self, client: httpx.AsyncClient, tile: Tile) -> list[dict] | None:
        """The tile's vehicles, or None if Futár says it holds too many."""
        south, west, north, east = tile
        try:
            response = await client.get(
                self.url,
                params={
                    "key": self.key,
                    "version": 4,
                    "includeReferences": "false",
                    "lat": (south + north) / 2,
                    "lon": (west + east) / 2,
                    "latSpan": (north - south) / 2,
                    "lonSpan": (east - west) / 2,
                },
            )
        except httpx.HTTPError as error:
            # The URL carries the key, so the original error is left out.
            raise FutarError(problem_of(error)) from None

        if response.status_code == 429:
            raise FutarRateLimited("HTTP 429")
        if response.status_code >= 400 and _status(response) != "LIMIT_EXCEEDED":
            raise FutarError(f"HTTP {response.status_code}")

        status = _status(response)
        if status == "LIMIT_EXCEEDED":
            return None
        if status != "OK":
            raise FutarError(f"status {status}")

        return response.json()["data"]["list"]


def _status(response: httpx.Response) -> str | None:
    try:
        return response.json().get("status")
    except ValueError:
        return None


def trams(vehicles: Sequence[dict]) -> list[OperatorVehicle]:
    """Futár's trams as the predictor's vehicles: IDs without Futár's prefix, stale positions left out, and of a
    vehicle reported by two tiles, the freshest report."""
    freshest: dict[str, OperatorVehicle] = {}
    for vehicle in vehicles:
        if vehicle.get("vehicleRouteType") != "TRAM" or vehicle.get("stale") or "location" not in vehicle:
            continue

        operator_vehicle = OperatorVehicle(
            vehicle_id=_without_prefix(vehicle["vehicleId"]),
            label=vehicle.get("label", ""),
            trip_id=_without_prefix(vehicle.get("tripId", "")),
            lat=vehicle["location"]["lat"],
            lon=vehicle["location"]["lon"],
            seen_at=vehicle.get("lastUpdateTime", 0),
            stopped_at=_without_prefix(vehicle.get("stopId", "")) if vehicle.get("status") == "STOPPED_AT" else "",
        )
        known = freshest.get(operator_vehicle.vehicle_id)
        if known is None or operator_vehicle.seen_at > known.seen_at:
            freshest[operator_vehicle.vehicle_id] = operator_vehicle

    return list(freshest.values())


def _without_prefix(entity_id: str) -> str:
    return entity_id.removeprefix(ID_PREFIX)


def split(tile: Tile) -> list[Tile]:
    south, west, north, east = tile
    middle_lat, middle_lon = (south + north) / 2, (west + east) / 2

    return [
        (south, west, middle_lat, middle_lon),
        (south, middle_lon, middle_lat, east),
        (middle_lat, west, north, middle_lon),
        (middle_lat, middle_lon, north, east),
    ]
