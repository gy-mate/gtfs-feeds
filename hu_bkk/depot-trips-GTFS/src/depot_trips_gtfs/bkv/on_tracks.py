"""Fits the runs' stops to the tracks the trams run on: leaves out platforms a tram doesn't pass, and ends each run on
the track of its vehicle's regular trip."""

import itertools
from collections.abc import Iterable, Mapping
from dataclasses import replace

from depot_trips_gtfs.bkv.schedule import ChainOnService, RunTrip
from depot_trips_gtfs.gtfs import Stop, TramFeed
from depot_trips_gtfs.paths import distance_metres
from depot_trips_gtfs.shapes import ShapeBuilder

# A platform farther than this from the tram's way is one it doesn't pass.
PASSED_METRES = 15
# The way on to the regular trip's next stop tells a run's track at its end only where it passes this close to the end.
# At a terminus loop it doesn't.
NEIGHBOURING_TRACK_METRES = 30
# A platform up to this far from a track stands at it.
AT_THE_TRACK_METRES = 4
# Platforms of a stop within this distance may stand in for each other. One farther on is a stop of its own on the way.
SIDE_BY_SIDE_METRES = 120


class TrackFitter:
    def __init__(self, builder: ShapeBuilder, feed: TramFeed, stops: Mapping[str, Stop]) -> None:
        self.builder = builder
        self.feed = feed
        self.stops = stops
        self._regular_hops = {
            hop for trip_stops in feed.trip_stops.values() for hop in itertools.pairwise(trip_stops.stop_ids)
        }

    def fit(self, chains: Iterable[ChainOnService]) -> None:
        for chain in chains:
            trips = [self._without_platforms_not_passed(trip) for trip in chain.trips]
            chain.trips = [self._on_the_regular_trips_track(trip, chain) for trip in trips]

    def _without_platforms_not_passed(self, trip: RunTrip) -> RunTrip:
        """Without the platforms the path finder joined to another of the same stop, which no regular trip does, though
        the tram's way between the stops on either side doesn't pass them."""
        index = 1
        while index < len(trip.stop_ids) - 1:
            before, platform, after = trip.stop_ids[index - 1 : index + 2]
            if self._is_joined_but_not_passed(before, platform, after):
                trip = trip.without_stop(index)
            else:
                index += 1

        return trip

    def _is_joined_but_not_passed(self, before: str, platform: str, after: str) -> bool:
        hops = ((before, platform), (platform, after))
        joined = any(hop not in self._regular_hops and self._same_stop(*hop) for hop in hops)
        if not joined or any(hop in self.builder.hints for hop in hops):
            return False

        way = self.builder.way(before, after)

        return bool(way) and self.builder.metres_off(way, platform) > PASSED_METRES

    def _on_the_regular_trips_track(self, trip: RunTrip, chain: ChainOnService) -> RunTrip:
        """The run that meets the vehicle's regular trip, with the stop that trip goes on to or comes from: its shape
        ends on that track. Where its own platform stands at another track, it ends at the regular trip's."""
        link = chain.link
        turns_within_one_stop = len(trip.stop_ids) < 2
        if link is None or trip.row is not chain.meeting_row or turns_within_one_stop:
            return trip

        pull_out = chain.chain.activity == "GF"
        regular_trip = self.feed.trip_stops[link.trip_id].stop_ids
        end, neighbour = trip.stop_ids[:-3:-1] if pull_out else trip.stop_ids[:2]
        away_from_end = regular_trip if pull_out else reversed(regular_trip)
        beyond = next((stop_id for stop_id in away_from_end if self._is_apart(stop_id, end)), None)
        last_hop = (neighbour, end) if pull_out else (end, neighbour)
        if beyond is None or last_hop in self.builder.hints:
            return trip

        way = self.builder.way(neighbour, beyond) if pull_out else self.builder.way(beyond, neighbour)
        # An end the paths file gives is where the tram stands, whatever track the way takes.
        farthest = AT_THE_TRACK_METRES if trip.path_decided else NEIGHBOURING_TRACK_METRES
        if not way or self.builder.metres_off(way, end) > farthest:
            return trip

        if self._stands_in_for(link.stop_id, end, way):
            trip = trip.with_end(link.stop_id, last=pull_out)

        return replace(trip, goes_on_to=beyond) if pull_out else replace(trip, comes_from=beyond)

    def _stands_in_for(self, regular_platform: str, end: str, way: list[tuple[float, float]]) -> bool:
        metres_off = self.builder.metres_off(way, end)

        return (
            metres_off > AT_THE_TRACK_METRES
            and self.builder.metres_off(way, regular_platform) < metres_off
            and self._same_stop(regular_platform, end)
            and not self._is_apart(regular_platform, end)
        )

    def _same_stop(self, one: str, other: str) -> bool:
        return self.stops[one].name == self.stops[other].name

    def _is_apart(self, one: str, other: str) -> bool:
        return distance_metres(self.stops[one], self.stops[other]) > SIDE_BY_SIDE_METRES
