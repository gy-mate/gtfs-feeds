import networkx

from depot_trips_gtfs.shapes import track_graph

# Two tracks meeting at a switch, node 3, which QLever writes as 19.0836917 in one way and 19.0836916 in the other.
WAY = "https://www.openstreetmap.org/way/"
MAIN = (f"{WAY}10", "LINESTRING(19.0830 47.4690,19.0833 47.4692,19.0836917 47.4694984)", "0:1 1:2 2:3")
SIDING = (f"{WAY}11", "LINESTRING(19.0836916 47.4694984,19.0840 47.4696,19.0845 47.4697)", "0:3 1:4 2:5")


def test_ways_sharing_a_node_meet_though_their_coordinates_differ() -> None:
    graph = track_graph([MAIN, SIDING])

    path = networkx.shortest_path(graph, (47.469, 19.083), (47.4697, 19.0845), weight="metres")

    assert (47.4694984, 19.0836917) in path
    assert graph.number_of_nodes() == 5


def test_a_ways_nodes_are_put_in_order_by_their_positions() -> None:
    shuffled = (*SIDING[:2], "2:5 0:3 1:4")

    graph = track_graph([MAIN, shuffled])

    assert graph.has_edge((47.4694984, 19.0836917), (47.4696, 19.084))
    assert graph.has_edge((47.4696, 19.084), (47.4697, 19.0845))


def test_crossings_are_marked_and_switches_are_not() -> None:
    graph = track_graph([MAIN, (*SIDING[:2], "0:3 1:4x 2:5")])

    assert [point for point, crossing in graph.nodes(data="crossing") if crossing] == [(47.4696, 19.084)]


def test_the_graph_knows_where_each_element_is() -> None:
    elements = track_graph([MAIN, SIDING]).graph["elements"]

    assert elements["node/3"] == ((47.4694984, 19.0836917),)
    assert elements["way/11"] == ((47.4694984, 19.0836917), (47.4696, 19.084), (47.4697, 19.0845))
