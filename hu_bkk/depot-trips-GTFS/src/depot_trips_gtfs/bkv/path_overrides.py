"""Where BKV's depot runs' path and shape decisions are kept: paths.yaml and shape_hops.yaml, beside the code."""

from pathlib import Path

import yaml

from depot_trips_gtfs.shapes import Anchor

PATHS_FILE = Path(__file__).with_name("paths.yaml")
SHAPE_HOPS_FILE = Path(__file__).with_name("shape_hops.yaml")


class UnresolvedShapeHopError(ValueError):
    """An OSM element of shape_hops.yaml has no points yet: `depot-trips-gtfs BKV resolve-shape-hops` adds them."""


def load_shape_hops(path: Path = SHAPE_HOPS_FILE) -> dict[tuple[str, str], tuple[Anchor, ...]]:
    """The OSM tracks chosen for hops: (from stop ID, to stop ID) → each node and way passed, in order."""
    if not path.exists():
        return {}

    hints = {}
    for entry in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
        anchors = []
        for element in entry["via"]:
            points = element.get("points")
            if not points:
                raise UnresolvedShapeHopError(
                    f"{element['element']} of the hop {entry['from']} → {entry['to']} in {path.name} has no points; "
                    "run `depot-trips-gtfs BKV resolve-shape-hops`"
                )

            anchors.append(Anchor(element["element"], tuple((float(lat), float(lon)) for lat, lon in points)))

        hints[(str(entry["from"]), str(entry["to"]))] = tuple(anchors)

    return hints
