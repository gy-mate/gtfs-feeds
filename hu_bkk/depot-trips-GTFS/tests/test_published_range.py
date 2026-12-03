from depot_trips_gtfs.bkv.depots import PublishingRules
from depot_trips_gtfs.bkv.schedule import _published_range


def rules(closed_gates: set[str] | None = None, pull_in_openings: dict[str, set[str]] | None = None) -> PublishingRules:
    return PublishingRules(
        closed_gates=frozenset(closed_gates or set()),
        pull_in_openings={gate: frozenset(stops) for gate, stops in (pull_in_openings or {}).items()},
        non_public_stops=frozenset({"DOBOZI"}),
    )


def test_pull_out_starts_after_the_non_public_stop_it_passes():
    path = ("BAROSS_GATE", "DOBOZI", "MAGDOLNA", "SALGOTARJANI", "HIDEGKUTI")

    assert _published_range(path, "GF", rules()) == (2, 4)


def test_pull_in_ends_before_the_non_public_stop_it_passes():
    path = ("HIDEGKUTI", "ASZTALOS", "MAGDOLNA", "DOBOZI", "BAROSS_GATE")

    assert _published_range(path, "FG", rules()) == (0, 2)


def test_closed_depot_gates_are_left_out_at_either_end():
    path = ("GATE", "A", "B", "GATE")

    assert _published_range(path, "GF", rules({"GATE"})) == (1, 2)


def test_nothing_is_published_when_fewer_than_two_stops_remain():
    path = ("SAVOYA_PARK", "GATE")

    assert _published_range(path, "FG", rules({"GATE"})) == (None, None)


def test_pull_in_from_an_opening_lets_passengers_off_at_the_gate():
    opened = rules({"GATE"}, {"GATE": {"SAVOYA_PARK"}})

    assert _published_range(("SAVOYA_PARK", "GATE"), "FG", opened) == (0, 1)
    assert _published_range(("FONYOD", "BUDAFOK_LINE_STOP", "GATE"), "FG", opened) == (0, 1)
    assert _published_range(("GATE", "SAVOYA_PARK", "LEANYKA"), "GF", opened) == (1, 2)
