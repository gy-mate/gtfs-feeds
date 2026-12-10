import asyncio

import httpx
import pytest

from depot_trips_gtfs.realtime.futar import TRAM_EXTENT, FutarError, FutarRateLimited, FutarVehicles, trams

URL = "https://futar.example/vehicles-for-location"


def vehicle(vehicle_id: str, seen_at: int, trip_id: str | None = None, **fields: object) -> dict:
    found = {
        "vehicleId": vehicle_id,
        "location": {"lat": 47.5, "lon": 19.05},
        "lastUpdateTime": seen_at,
        "vehicleRouteType": "TRAM",
        "label": "Lehel utca",
    }
    if trip_id is not None:
        found["tripId"] = trip_id

    return {**found, **fields}


def test_trams_lose_futars_prefix_and_keep_their_freshest_report() -> None:
    reported = [
        vehicle("BKK_2001", 100, "BKK_D2740784948"),
        vehicle("BKK_2001", 160, "BKK_D2740784948", location={"lat": 47.51, "lon": 19.05}),
        vehicle("BKK_591", 150),
        vehicle("BKK_4510", 150, stale=True),
        vehicle("BKK_100", 150, vehicleRouteType="BUS"),
    ]

    found = {tram.vehicle_id: tram for tram in trams(reported)}

    assert set(found) == {"2001", "591"}
    assert (found["2001"].trip_id, found["2001"].lat, found["2001"].seen_at) == ("D2740784948", 47.51, 160)
    # A tram without a trip, e.g. on a depot run, is kept.
    assert found["591"].trip_id == ""


def test_a_tram_standing_at_a_stop_names_it() -> None:
    reported = [
        vehicle("BKK_2001", 100, status="STOPPED_AT", stopId="BKK_F01384"),
        vehicle("BKK_2002", 100, status="IN_TRANSIT_TO", stopId="BKK_F01388"),
    ]

    found = {tram.vehicle_id: tram.stopped_at for tram in trams(reported)}

    assert found == {"2001": "F01384", "2002": ""}


def answering(handle) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def ok(*vehicles: dict) -> httpx.Response:
    return httpx.Response(200, json={"status": "OK", "code": 200, "data": {"list": list(vehicles)}})


def test_a_tile_with_too_many_vehicles_is_split_and_stays_split() -> None:
    first_tile = FutarVehicles(URL, "key", 10).tiles[0]
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        centre = (float(request.url.params["lat"]), float(request.url.params["lon"]))
        if centre == ((first_tile[0] + first_tile[2]) / 2, (first_tile[1] + first_tile[3]) / 2):
            return httpx.Response(400, json={"status": "LIMIT_EXCEEDED", "code": 400, "text": "API limit exceeded."})

        return ok(vehicle(f"BKK_{len(requests)}", 100))

    futar = FutarVehicles(URL, "key", 10)

    async def twice() -> tuple[list, list]:
        async with answering(handle) as client:
            return await futar.fetch(client, 0), await futar.fetch(client, 10)

    first, second = asyncio.run(twice())

    assert (len(first), len(second)) == (7, 7)
    assert len(futar.tiles) == 7
    # 1 refused, 4 halves of it, 3 others; then the 7 remembered tiles.
    assert len(requests) == 8 + 7
    assert requests[0].url.params["key"] == "key"
    assert first_tile not in futar.tiles and futar.tiles[0][:2] == TRAM_EXTENT[:2]


def test_a_rate_limited_futar_is_left_alone_for_a_while() -> None:
    futar = FutarVehicles(URL, "key", 10)

    async def fetch() -> None:
        async with answering(lambda _: httpx.Response(429)) as client:
            await futar.fetch(client, 1000)

    with pytest.raises(FutarRateLimited):
        asyncio.run(fetch())

    assert futar.waiting(1005)
    assert not futar.waiting(1011)


def test_a_futar_error_names_no_key() -> None:
    futar = FutarVehicles(URL, "secret-key", 10)

    async def fetch() -> None:
        async with answering(lambda _: httpx.Response(500, text="oops")) as client:
            await futar.fetch(client, 0)

    with pytest.raises(FutarError) as raised:
        asyncio.run(fetch())

    assert str(raised.value) == "HTTP 500 from Futár"
