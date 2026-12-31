"""Fills in the points of shape_hops.yaml's OSM elements from one fixed OSM extract, the one the file's header names.
The build looks the elements up in OSM's current tracks, and takes the points from the file for those OSM no longer has.
Run on a developer's computer only: osmium is a dev dependency."""

import logging
import re
from collections.abc import Iterable
from pathlib import Path

import osmium
import osmium.filter
import osmium.osm
import yaml

from depot_trips_gtfs.bkv.path_overrides import SHAPE_HOPS_FILE

logger = logging.getLogger(__name__)

ELEMENT_PATTERN = re.compile(r"(node|way)/(\d+)")
# About 1 cm.
COORDINATE_DECIMALS = 7


class MissingOsmElementError(LookupError):
    """An element of shape_hops.yaml isn't in the extract."""


def resolve_shape_hops(pbf: Path, path: Path = SHAPE_HOPS_FILE) -> None:
    """Write the points of every element in the file: a node's location, a way's nodes' locations in order."""
    text = path.read_text(encoding="utf-8")
    entries = yaml.safe_load(text) or []
    elements = [element for entry in entries for element in entry["via"]]
    wanted = [_parse(element["element"]) for element in elements]

    way_nodes = _way_nodes(pbf, {osm_id for kind, osm_id in wanted if kind == "way"})
    node_ids = {osm_id for kind, osm_id in wanted if kind == "node"}
    locations = _node_locations(pbf, node_ids | {node_id for nodes in way_nodes.values() for node_id in nodes})

    for element, (kind, osm_id) in zip(elements, wanted, strict=True):
        node_ids_passed = [osm_id] if kind == "node" else way_nodes[osm_id]
        element["points"] = [list(locations[node_id]) for node_id in node_ids_passed]

    dumped = yaml.dump(entries, Dumper=_Dumper, sort_keys=False, allow_unicode=True, default_flow_style=None, width=120)
    path.write_text(_leading_comments(text) + dumped, encoding="utf-8")
    logger.info("Resolved %d OSM elements of %d hops from %s into %s", len(elements), len(entries), pbf.name, path)


class _Dumper(yaml.SafeDumper):
    """Quotes stop IDs made of digits, as paths.yaml does: unquoted, YAML 1.2 readers would take 008864 for 8864."""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"' if value.isdigit() else None)


_Dumper.add_representer(str, _represent_str)


def _parse(element: str) -> tuple[str, int]:
    match = ELEMENT_PATTERN.fullmatch(element)
    if match is None:
        raise ValueError(f"{element!r} is neither node/<id> nor way/<id>")

    return match[1], int(match[2])


def _way_nodes(pbf: Path, way_ids: set[int]) -> dict[int, list[int]]:
    """The node IDs of each way, in order."""
    if not way_ids:
        return {}

    processor = osmium.FileProcessor(pbf, osmium.osm.WAY).with_filter(osmium.filter.IdFilter(way_ids))
    way_nodes = {way.id: [node.ref for node in way.nodes] for way in processor if isinstance(way, osmium.osm.Way)}
    _raise_if_missing("way", way_ids - way_nodes.keys(), pbf)

    return way_nodes


def _node_locations(pbf: Path, node_ids: set[int]) -> dict[int, tuple[float, float]]:
    """(lat, lon) of each node."""
    if not node_ids:
        return {}

    processor = osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(node_ids))
    locations = {
        node.id: (round(node.location.lat, COORDINATE_DECIMALS), round(node.location.lon, COORDINATE_DECIMALS))
        for node in processor
        if isinstance(node, osmium.osm.Node)
    }
    _raise_if_missing("node", node_ids - locations.keys(), pbf)

    return locations


def _raise_if_missing(kind: str, osm_ids: Iterable[int], pbf: Path) -> None:
    missing = sorted(osm_ids)
    if missing:
        raise MissingOsmElementError(f"{', '.join(f'{kind}/{osm_id}' for osm_id in missing)} isn't in {pbf.name}")


def _leading_comments(text: str) -> str:
    """The file's header: its comment and blank lines before the first entry."""
    header = []
    for line in text.splitlines(keepends=True):
        if line.strip() and not line.lstrip().startswith("#"):
            break

        header.append(line)

    return "".join(header)
