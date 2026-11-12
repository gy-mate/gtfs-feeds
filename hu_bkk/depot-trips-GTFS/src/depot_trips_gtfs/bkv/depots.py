"""Where the sheet's depot codes (0031xx) are in GTFS, and the depot gates BKK's feed lacks, read from OSM."""

from dataclasses import dataclass

import httpx

from depot_trips_gtfs.gtfs import Stop

OSM_NODE_URL = "https://api.openstreetmap.org/api/0.6/node/{node_id}.json"
USER_AGENT = "depot-trips-gtfs (https://github.com/gy-mate/gtfs-feeds)"
WHEELCHAIR_BOARDING = {"yes": "1", "limited": "1", "no": "2"}


@dataclass(frozen=True)
class GateStop:
    """A depot gate BKK publishes as a stop, as BKK wrote it, for feeds published before it was."""

    stop_id: str
    name: str
    lat: float
    lon: float


@dataclass(frozen=True)
class Depot:
    """`track_joins` are the stops the depot's tracks lead to; when empty, the nearest stops are assumed."""

    name: str
    gate: GateStop | None = None
    osm_node_id: int | None = None
    track_joins: tuple[str, ...] = ()


# Keyed by the sheet's depot code. A depot either has a gate stop in BKK's feed, or an OSM node whose ref:bkk becomes
# its stop_id.
DEPOTS = {
    "003107": Depot("Budafok kocsiszín", gate=GateStop("091799", "Budafok kocsiszín", 47.440398, 19.036339)),
    "003108": Depot(
        "Kelenföld kocsiszín", gate=GateStop("009639", "Kelenföld kocsiszín (Csóka kapu)", 47.470139, 19.027137)
    ),
    "003109": Depot("Szépilona kocsiszín", osm_node_id=647103844),
    "003110": Depot("Zugló kocsiszín", osm_node_id=1356382131),
    "003111": Depot("Baross kocsiszín", gate=GateStop("047875", "Orczy tér (Baross kocsiszín)", 47.489544, 19.090388)),
    "003112": Depot(
        "Angyalföld kocsiszín",
        gate=GateStop("009646", "Angyalföld kocsiszín (Pozsonyi kapu)", 47.551014, 19.091714),
    ),
    "003113": Depot("Száva kocsiszín", gate=GateStop("044127", "Száva kocsiszín", 47.466395, 19.123091)),
    "003114": Depot("Hungária kocsiszín", osm_node_id=1103805367),
    "003115": Depot("Ferencváros kocsiszín", osm_node_id=11774461000),
}
DEPOT_CODE_PREFIX = "0031"


@dataclass(frozen=True)
class DepotStops:
    stop_ids_by_code: dict[str, str]
    new_stops: list[Stop]
    new_stop_wheelchair_boarding: dict[str, str]
    track_joins_by_stop_id: dict[str, tuple[str, ...]]


def resolve_depot_stops(known_stop_ids: set[str], client: httpx.Client) -> DepotStops:
    stop_ids_by_code = {}
    new_stops = []
    wheelchair_boarding = {}
    track_joins_by_stop_id = {}

    for code, depot in DEPOTS.items():
        if depot.gate is not None:
            track_joins_by_stop_id[depot.gate.stop_id] = depot.track_joins
            stop_ids_by_code[code] = depot.gate.stop_id
            if depot.gate.stop_id not in known_stop_ids:
                new_stops.append(Stop(depot.gate.stop_id, depot.gate.name, depot.gate.lat, depot.gate.lon))
            continue

        assert depot.osm_node_id is not None
        response = client.get(OSM_NODE_URL.format(node_id=depot.osm_node_id), headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        node = response.json()["elements"][0]
        tags = node.get("tags", {})

        stop_id = tags["ref:bkk"]
        stop_ids_by_code[code] = stop_id
        track_joins_by_stop_id[stop_id] = depot.track_joins
        if stop_id in known_stop_ids:
            continue

        new_stops.append(Stop(stop_id, tags.get("name", depot.name), float(node["lat"]), float(node["lon"])))
        wheelchair_boarding[stop_id] = WHEELCHAIR_BOARDING.get(tags.get("wheelchair", ""), "")

    return DepotStops(stop_ids_by_code, new_stops, wheelchair_boarding, track_joins_by_stop_id)


def stop_rows(depot_stops: DepotStops) -> list[dict[str, str]]:
    """The new depot gates as stops.txt rows; BKK writes each stop_id as its stop_code too."""
    return [
        {
            "stop_id": stop.stop_id,
            "stop_name": stop.name,
            "stop_lat": f"{stop.lat:.7f}",
            "stop_lon": f"{stop.lon:.7f}",
            "stop_code": stop.stop_id,
            "wheelchair_boarding": depot_stops.new_stop_wheelchair_boarding.get(stop.stop_id, ""),
        }
        for stop in depot_stops.new_stops
    ]
