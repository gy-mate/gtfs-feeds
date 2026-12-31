"""Where BKV's depot runs' path and shape decisions are kept: paths.yaml and shape_hops.yaml, beside the code."""

import datetime
from pathlib import Path

import yaml

from depot_trips_gtfs.shapes import Anchor

PATHS_FILE = Path(__file__).with_name("paths.yaml")
SHAPE_HOPS_FILE = Path(__file__).with_name("shape_hops.yaml")


def load_shape_hops(path: Path = SHAPE_HOPS_FILE) -> dict[tuple[str, str], tuple[Anchor, ...]]:
    """The OSM tracks chosen for hops: (from stop ID, to stop ID) → each node and way passed, in order."""
    if not path.exists():
        return {}

    hints = {}
    for entry in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
        chosen = entry.get("chosen")
        if not isinstance(chosen, datetime.datetime) or chosen.tzinfo is None:
            raise ValueError(
                f"{path.name}: `chosen` of the hop {entry['from']} → {entry['to']} must be a time with its UTC offset, "
                f"such as 2026-12-31T01:48:18+01:00, not {chosen}"
            )

        hints[(str(entry["from"]), str(entry["to"]))] = tuple(
            Anchor(passed["element"], chosen) for passed in entry["via"]
        )

    return hints
