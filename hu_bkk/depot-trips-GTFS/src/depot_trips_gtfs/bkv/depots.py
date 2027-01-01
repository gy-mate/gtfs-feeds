"""Where the sheet's depot codes (0031xx) are in GTFS, and the depot gates BKK's feed lacks, read from OSM."""

from dataclasses import dataclass, field

import httpx

from depot_trips_gtfs.gtfs import Stop, TramFeed
from depot_trips_gtfs.paths import TramNetwork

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
    """`track_joins` are the stops the depot's tracks lead to; when empty, the nearest stops are assumed.
    Passengers can't get on or off at most depot gates; `passengers_use_gate` marks the ones where they can, and
    `pull_ins_alight_at_gate_from` the stops from which pull-ins let passengers off at the gate. `osm_area` is the
    OSM way or relation of the depot's grounds, as "way/<id>" or "relation/<id>"."""

    name: str
    gate: GateStop | None = None
    osm_node_id: int | None = None
    track_joins: tuple[str, ...] = ()
    passengers_use_gate: bool = False
    pull_ins_alight_at_gate_from: tuple[str, ...] = ()
    osm_area: str = ""
    # Where runs leaving the depot start, when that is another stop than `gate`, where they arrive, and where its
    # tracks lead.
    departure_gate: str | None = None
    departure_track_joins: tuple[str, ...] = ()


# Keyed by the sheet's depot code. A depot either has a gate stop in BKK's feed, or an OSM node whose ref:bkk becomes
# its stop_id.
DEPOTS = {
    "003107": Depot(
        "Budafok kocsiszín",
        gate=GateStop("091799", "Budafok kocsiszín", 47.440398, 19.036339),
        track_joins=("F02031", "F02029", "F01905", "F01903", "F01902", "F01904", "008802"),
        # Pull-ins from the south, via Savoya Park or Budafoki elágazás, let passengers off at the gate.
        pull_ins_alight_at_gate_from=("008802", "F01902", "F01903", "F01904", "F01905"),
        osm_area="way/34155674",
    ),
    "003108": Depot(
        "Kelenföld kocsiszín",
        gate=GateStop("009639", "Kelenföld kocsiszín (Csóka kapu)", 47.470139, 19.027137),
        track_joins=("F02038", "F02039", "F02040", "F02042"),
        osm_area="way/228345179",
    ),
    "003109": Depot(
        "Szépilona kocsiszín",
        osm_node_id=647103844,
        track_joins=("008731", "F00167", "008003"),
        osm_area="relation/19682583",
    ),
    "003110": Depot(
        "Zugló kocsiszín",
        osm_node_id=1356382131,
        track_joins=("F02832", "F02831", "F02814", "F02967"),
        osm_area="way/95352740",
    ),
    "003111": Depot(
        "Baross kocsiszín",
        gate=GateStop("047875", "Orczy tér (Baross kocsiszín)", 47.489544, 19.090388),
        # Runs arrive at 047875 and leave southeast from 044301, its stop in that direction, as BKK's own trips do.
        # Its tracks lead out onto Orczy tér and, along Dobozi utca, to Teleki László tér. Runs leaving or arriving by
        # its northwest exit, or along the ways to Orczy tér, pass neither; paths.yaml starts or ends them at their
        # first or last stop.
        track_joins=("F01219", "F01220", "F01330"),
        passengers_use_gate=True,
        osm_area="way/95352710",
        departure_gate="044301",
        departure_track_joins=("F01181",),
    ),
    "003112": Depot(
        "Angyalföld kocsiszín",
        gate=GateStop("009646", "Angyalföld kocsiszín (Pozsonyi kapu)", 47.551014, 19.091714),
        track_joins=("091816", "091817", "F00822", "F00823"),
        osm_area="relation/3928032",
    ),
    "003113": Depot(
        "Száva kocsiszín",
        gate=GateStop("044127", "Száva kocsiszín", 47.466395, 19.123091),
        track_joins=("F01461", "F03930"),
        osm_area="relation/3958740",
    ),
    "003114": Depot(
        "Hungária kocsiszín",
        osm_node_id=1103805367,
        track_joins=("008262", "F01271", "F01275", "F01278", "F01279"),
        osm_area="way/95352627",
    ),
    "003115": Depot(
        "Ferencváros kocsiszín",
        osm_node_id=11774461000,
        track_joins=("F01502", "F01503"),
        osm_area="way/228380599",
    ),
}
DEPOT_CODE_PREFIX = "0031"

# The OSM nodes of stops on the street that BKK's feed lacks; the ref:bkk of each becomes its stop_id.
STOPS_BKK_LACKS = (
    724853506,  # 082201, Bécsi út / Vörösvári út, where line 17's pull-outs and the pull-ins wait
)

# Stops passengers of no depot run may use. A pull-out passing one is published from the stop after it, a pull-in
# up to the stop before it. None at the moment.
NON_PUBLIC_STOP_IDS: frozenset[str] = frozenset()

# Stops BKK's feed has but the street doesn't, which the tram network skips: no depot run's path passes them.
NONEXISTENT_STOP_IDS = frozenset(
    {
        "050135",  # Teleki László tér (Dobozi utca), on the 37A's turning tracks in BKK's feed
    }
)


@dataclass(frozen=True)
class PublishingRules:
    """Which stops of a run passengers may use: never the closed depot gates, except where a pull-in arrives from one
    of the gate's `pull_in_openings`, and never the non-public stops."""

    closed_gates: frozenset[str]
    pull_in_openings: dict[str, frozenset[str]]
    non_public_stops: frozenset[str]

    def pull_in_alights_at_gate(self, gate: str, previous_stop: str) -> bool:
        return previous_stop in self.pull_in_openings.get(gate, frozenset())


@dataclass(frozen=True)
class DepotStops:
    stop_ids_by_code: dict[str, str]
    new_stops: list[Stop]
    new_stop_wheelchair_boarding: dict[str, str]
    track_joins_by_stop_id: dict[str, tuple[str, ...]]
    publishing_rules: PublishingRules
    # The gates runs leaving a depot start at, where it has one apart from `stop_ids_by_code`'s.
    departure_stop_ids_by_code: dict[str, str] = field(default_factory=dict)


def tram_network(feed: TramFeed, depot_stops: DepotStops) -> TramNetwork:
    """BKV's tram network: BKK's tram tracks, the depots' gates and tracks, without the stops that don't exist."""
    return TramNetwork(
        feed,
        depot_stops.stop_ids_by_code,
        depot_stops.new_stops,
        depot_stops.track_joins_by_stop_id,
        skipped_stop_ids=NONEXISTENT_STOP_IDS,
        depot_departure_stop_ids_by_code=depot_stops.departure_stop_ids_by_code,
    )


def resolve_depot_stops(known_stop_ids: set[str], client: httpx.Client) -> DepotStops:
    stop_ids_by_code = {}
    new_stops = []
    wheelchair_boarding = {}
    track_joins_by_stop_id = {}

    departure_stop_ids_by_code = {}
    for code, depot in DEPOTS.items():
        if depot.departure_gate is not None:
            departure_stop_ids_by_code[code] = depot.departure_gate
            track_joins_by_stop_id[depot.departure_gate] = depot.departure_track_joins

        if depot.gate is not None:
            track_joins_by_stop_id[depot.gate.stop_id] = depot.track_joins
            stop_ids_by_code[code] = depot.gate.stop_id
            if depot.gate.stop_id not in known_stop_ids:
                new_stops.append(Stop(depot.gate.stop_id, depot.gate.name, depot.gate.lat, depot.gate.lon))
            continue

        assert depot.osm_node_id is not None
        gate, boarding = _osm_stop(depot.osm_node_id, client)
        stop_ids_by_code[code] = gate.stop_id
        track_joins_by_stop_id[gate.stop_id] = depot.track_joins
        if gate.stop_id not in known_stop_ids:
            new_stops.append(gate)
            wheelchair_boarding[gate.stop_id] = boarding

    for node_id in STOPS_BKK_LACKS:
        stop, boarding = _osm_stop(node_id, client)
        if stop.stop_id not in known_stop_ids:
            new_stops.append(stop)
            wheelchair_boarding[stop.stop_id] = boarding

    publishing_rules = PublishingRules(
        closed_gates=frozenset(
            stop_id
            for code, depot in DEPOTS.items()
            if not depot.passengers_use_gate
            for stop_id in (stop_ids_by_code[code], departure_stop_ids_by_code.get(code))
            if stop_id is not None
        ),
        pull_in_openings={
            stop_ids_by_code[code]: frozenset(depot.pull_ins_alight_at_gate_from)
            for code, depot in DEPOTS.items()
            if depot.pull_ins_alight_at_gate_from
        },
        non_public_stops=NON_PUBLIC_STOP_IDS,
    )

    return DepotStops(
        stop_ids_by_code,
        new_stops,
        wheelchair_boarding,
        track_joins_by_stop_id,
        publishing_rules,
        departure_stop_ids_by_code,
    )


def _osm_stop(node_id: int, client: httpx.Client) -> tuple[Stop, str]:
    """An OSM node as a stop, with its wheelchair_boarding."""
    response = client.get(OSM_NODE_URL.format(node_id=node_id), headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    node = response.json()["elements"][0]
    tags = node["tags"]
    stop = Stop(tags["ref:bkk"], tags["name"], float(node["lat"]), float(node["lon"]))

    return stop, WHEELCHAIR_BOARDING.get(tags.get("wheelchair", ""), "")


def stop_rows(depot_stops: DepotStops) -> list[dict[str, str]]:
    """The stops BKK's feed lacks as stops.txt rows; BKK writes each stop_id as its stop_code too."""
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
