"""The termini where a pull-out's last stop depends on the trams standing there, with the tracks at their stops."""

from depot_trips_gtfs.realtime.geometry import LastStopChoice, Platform

# Bécsi út / Vörösvári út, from the east: the trams take the kiskör, the short way to 082201 (OSM node 724853506), and
# while that is occupied the nagykör, the long way round by Vörösvári út to F00568 (732464691, and 732464468 on the
# stub beside it). Points of OSM's tracks around the stops.
BECSI_UT = LastStopChoice(
    usual=Platform(
        "082201",
        tracks=(
            # Ways 58473796 and 1370252097, where the trams stand: up to 45 m before the stop's node.
            (
                (47.548110, 19.029997),
                (47.548123, 19.029872),
                (47.548122, 19.029792),
                (47.548118, 19.029711),
                (47.548107, 19.029631),
                (47.548091, 19.029553),
                (47.548070, 19.029477),
                (47.548043, 19.029406),
                (47.548012, 19.029338),
                (47.547977, 19.029276),
                (47.547926, 19.029205),
                (47.547874, 19.029148),
                (47.547828, 19.029108),
            ),
        ),
    ),
    other=Platform(
        "F00568",
        tracks=(
            # Ways 275118523 and 58473788, the siding.
            (
                (47.549000, 19.028948),
                (47.548933, 19.028923),
                (47.548879, 19.028920),
                (47.548601, 19.028920),
                (47.548517, 19.028920),
                (47.548145, 19.028915),
                (47.547956, 19.028911),
                (47.547824, 19.028908),
            ),
            # Way 121097634, the stub.
            (
                (47.548590, 19.029035),
                (47.548514, 19.029032),
                (47.548137, 19.029039),
                (47.548012, 19.029028),
                (47.547943, 19.029022),
                (47.547773, 19.029017),
            ),
        ),
    ),
)

LAST_STOP_CHOICES = (BECSI_UT,)
