"""Distances between coordinates, and the stops whose tracks a tram may stand on."""

import itertools
import math
from dataclasses import dataclass

# A tram whose reported position is up to this far from a track stands on it.
ON_TRACK_METRES = 10

type Point = tuple[float, float]


@dataclass(frozen=True)
class Platform:
    """A stop, and the tracks trams stand on at it, each as its points' (latitude, longitude)."""

    stop_id: str
    tracks: tuple[tuple[Point, ...], ...]

    def metres_from(self, lat: float, lon: float) -> float:
        """How far its nearest track is."""
        return min(
            projection(lat, lon, start, end)[1] for track in self.tracks for start, end in itertools.pairwise(track)
        )


@dataclass(frozen=True)
class LastStopChoice:
    """Two stops of a terminus: pull-outs end at the usual one, or at the other while another tram occupies that."""

    usual: Platform
    other: Platform

    def stop_at(self, lat: float, lon: float) -> str | None:
        """The stop on whose track a tram there stands, if on either's."""
        metres, stop_id = min(
            (platform.metres_from(lat, lon), platform.stop_id) for platform in (self.usual, self.other)
        )

        return stop_id if metres <= ON_TRACK_METRES else None


def projection(lat: float, lon: float, start: Point, end: Point) -> tuple[float, float]:
    """How far along the stretch from `start` to `end` the point lies (0–1), and how far from it, in metres."""
    scale = math.cos(math.radians(lat))
    ax, ay = start[1] * scale, start[0]
    bx, by = end[1] * scale, end[0]
    px, py = lon * scale, lat
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_squared))
    nearest_lat, nearest_lon = ay + dy * fraction, (ax + dx * fraction) / scale

    return fraction, metres_between(lat, lon, nearest_lat, nearest_lon)


def metres_between(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    mean_latitude = math.radians((lat_a + lat_b) / 2)
    north = math.radians(lat_b - lat_a) * 6_371_000
    east = math.radians(lon_b - lon_a) * 6_371_000 * math.cos(mean_latitude)

    return math.hypot(north, east)
