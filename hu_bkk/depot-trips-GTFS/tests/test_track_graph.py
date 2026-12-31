import networkx

from depot_trips_gtfs.shapes import track_graph

# Two tracks meeting at node 3, a switch; another track crosses the second at node 4.
NODES = [
    {"type": "node", "id": 1, "lat": 47.4690, "lon": 19.0830},
    {"type": "node", "id": 2, "lat": 47.4692, "lon": 19.0833},
    {"type": "node", "id": 3, "lat": 47.4694984, "lon": 19.0836917, "tags": {"railway": "switch"}},
    {"type": "node", "id": 4, "lat": 47.4696, "lon": 19.0840, "tags": {"railway": "railway_crossing"}},
    {"type": "node", "id": 5, "lat": 47.4697, "lon": 19.0845},
]
MAIN = {"type": "way", "id": 10, "nodes": [1, 2, 3], "tags": {"railway": "tram"}}
SIDING = {"type": "way", "id": 11, "nodes": [3, 4, 5], "tags": {"railway": "tram"}}


def test_ways_meet_where_they_share_a_node() -> None:
    graph = track_graph([MAIN, SIDING, *NODES])

    path = networkx.shortest_path(graph, (47.469, 19.083), (47.4697, 19.0845), weight="metres")

    assert path == [(node["lat"], node["lon"]) for node in NODES]
    assert graph.number_of_nodes() == 5


def test_the_graph_is_the_same_in_whichever_order_a_server_lists_the_elements() -> None:
    one = track_graph([MAIN, SIDING, *NODES])
    other = track_graph([*reversed(NODES), SIDING, MAIN])

    assert list(one.edges(data=True)) == list(other.edges(data=True))
    assert one.graph == other.graph


def test_crossings_are_marked_and_switches_are_not() -> None:
    graph = track_graph([MAIN, SIDING, *NODES])

    assert [point for point, crossing in graph.nodes(data="crossing") if crossing] == [(47.4696, 19.084)]


def test_the_graph_knows_where_each_element_is() -> None:
    elements = track_graph([MAIN, SIDING, *NODES]).graph["elements"]

    assert elements["node/3"] == ((47.4694984, 19.0836917),)
    assert elements["way/11"] == ((47.4694984, 19.0836917), (47.4696, 19.084), (47.4697, 19.0845))
