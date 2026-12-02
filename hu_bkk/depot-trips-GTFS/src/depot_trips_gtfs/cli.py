"""depot-trips-gtfs: builds and serves feeds of passenger-carrying depot runs, one operator per command."""

import argparse
import asyncio
import logging
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(prog="depot-trips-gtfs", description=__doc__)
    operators = parser.add_subparsers(dest="operator", required=True, metavar="OPERATOR")

    bkv = operators.add_parser("BKV", help="BKV's tram depot runs, on BKK's feeds")
    bkv_commands = bkv.add_subparsers(dest="command", required=True, metavar="COMMAND")

    build = bkv_commands.add_parser("build", help="build gtfs_hu_bkv_depot-trips.zip and the realtime index")
    build.add_argument("--gtfs", help="BKK's GTFS Schedule zip (default: download BKK's current feed)")
    build.add_argument("--sheet", help="BKV's Kocsiszíni menetek workbook, a path or an s3:// URI (default: on S3)")
    build.add_argument(
        "--out-dir", type=Path, help="where to write the feed and the index (default: a temporary directory)"
    )
    build.add_argument("--upload", action="store_true", help="upload the feed and the index to S3")

    realtime = bkv_commands.add_parser("realtime", help="serve hu_bkv_depot-trips TripUpdates, made from BKK's feeds")
    realtime.add_argument("--index", help="the index `build` made, a path or an s3:// URI (default: on S3)")
    realtime.add_argument("--host", default="0.0.0.0", help="address to listen on (default: 0.0.0.0)")
    realtime.add_argument("--port", type=int, default=8000, help="port to listen on (default: 8000)")
    realtime.add_argument("--once", type=Path, help="make the feed once, write it to this file and stop")

    review = bkv_commands.add_parser("review-paths", help="list the runs whose path needs a decision in paths.yaml")
    review.add_argument("--gtfs", type=Path, required=True, help="BKK's GTFS Schedule zip")
    review.add_argument("--sheet", type=Path, required=True, help="BKV's Kocsiszíni menetek workbook")
    review.add_argument("--out", type=Path, required=True, help="JSON report to write")

    verify = bkv_commands.add_parser(
        "verify-paths", help="compare the runs' paths with trams seen in recorded VehiclePositions snapshots"
    )
    verify.add_argument("--gtfs", type=Path, required=True, help="BKK's GTFS Schedule zip the sheet's paths run on")
    verify.add_argument("--sheet", type=Path, required=True, help="BKV's Kocsiszíni menetek workbook")
    verify.add_argument(
        "--observed-gtfs", type=Path, required=True, help="BKK's GTFS Schedule zip valid while the snapshots were taken"
    )
    verify.add_argument(
        "--snapshots",
        type=Path,
        required=True,
        help="directory of VehiclePositions-*.pb and Alerts-*.pb snapshots, named so they sort by time",
    )
    verify.add_argument("--out", type=Path, required=True, help="JSON report to write")

    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if arguments.command == "build":
        from depot_trips_gtfs.bkv.build import build_and_upload

        build_and_upload(arguments.gtfs, arguments.sheet, arguments.out_dir, arguments.upload)

    elif arguments.command == "realtime":
        from depot_trips_gtfs.bkv.realtime import realtime_config
        from depot_trips_gtfs.realtime.server import make_once, serve

        config = realtime_config(arguments.index)
        if arguments.once:
            arguments.once.write_bytes(asyncio.run(make_once(config)))
        else:
            serve(config, arguments.host, arguments.port)

    elif arguments.command == "review-paths":
        from depot_trips_gtfs.bkv.review import review_paths

        review_paths(arguments.gtfs, arguments.sheet, arguments.out)

    elif arguments.command == "verify-paths":
        from depot_trips_gtfs.bkv.verify import verify_paths

        verify_paths(arguments.gtfs, arguments.sheet, arguments.observed_gtfs, arguments.snapshots, arguments.out)
