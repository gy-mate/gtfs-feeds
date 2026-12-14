"""depot-trips-gtfs: builds and serves feeds of passenger-carrying depot runs, one operator per command."""

import argparse
import asyncio
import logging
from pathlib import Path

logger = logging.getLogger("depot_trips_gtfs.cli")


def main() -> None:
    parser = argparse.ArgumentParser(prog="depot-trips-gtfs", description=__doc__)
    operators = parser.add_subparsers(dest="operator", required=True, metavar="OPERATOR")

    bkv = operators.add_parser("BKV", help="BKV's tram depot runs, on BKK's feeds")
    bkv_commands = bkv.add_subparsers(dest="command", required=True, metavar="COMMAND")

    build = bkv_commands.add_parser(
        "build",
        help="build the depot feed into PostgreSQL from each day's sheet, and write gtfs_hu_bkv_depot-trips.zip",
    )
    build.add_argument("--gtfs", help="BKK's GTFS Schedule zip (default: download BKK's current feed)")
    build.add_argument(
        "--sheets",
        help="BKV's day sheets: a folder of .xlsx files or an s3:// prefix (default: where the FOI replies' are)",
    )
    build.add_argument("--out-dir", type=Path, help="where to write the zip (default: a temporary directory)")
    build.add_argument("--upload", action="store_true", help="upload the zip to S3 when it changed")

    realtime = bkv_commands.add_parser(
        "realtime", help="serve hu_bkv_depot-trips TripUpdates, made from BKK's feeds and the depot feed in PostgreSQL"
    )
    realtime.add_argument("--host", default="0.0.0.0", help="address to listen on (default: 0.0.0.0)")
    realtime.add_argument("--port", type=int, default=8000, help="port to listen on (default: 8000)")
    realtime.add_argument("--once", type=Path, help="make the feed once, write it to this file and stop")

    bkv_commands.add_parser(
        "prune-passed-stops", help="delete the realtime feed's passed stops of the days it no longer uses"
    )

    review = bkv_commands.add_parser("review-paths", help="list the runs whose path needs a decision in paths.yaml")
    review.add_argument("--gtfs", type=Path, required=True, help="BKK's GTFS Schedule zip")
    review.add_argument(
        "--sheet", type=Path, nargs="+", required=True, help="BKV's Kocsiszíni menetek workbooks, e.g. a day's each"
    )
    review.add_argument("--out", type=Path, required=True, help="JSON report to write")

    resolve = bkv_commands.add_parser(
        "resolve-shape-hops",
        help="write the points of shape_hops.yaml's OSM nodes and ways, read from the OSM extract its header names",
    )
    resolve.add_argument("--pbf", type=Path, required=True, help="that OSM extract (.osm.pbf), downloaded")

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

    foi = bkv_commands.add_parser(
        "foi", help="ask BKV for its depot runs under the FOI act, and take in and forward the replies"
    )
    foi.add_argument("--gtfs", type=Path, help="BKK's GTFS Schedule zip to take the covered days from (default: BKK's)")
    foi.add_argument("--dry-run", action="store_true", help="print what would be sent and archived; change nothing")

    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)

    from depot_trips_gtfs.notify import install_error_mail

    error_mail = install_error_mail(arguments.command)
    try:
        _run(arguments)
    except BaseException as error:
        exited_cleanly = isinstance(error, SystemExit) and not error.code
        if not exited_cleanly and not isinstance(error, KeyboardInterrupt):
            logger.exception("%s failed", arguments.command)
        if error_mail is not None:
            error_mail.finish(succeeded=exited_cleanly)
        raise

    if error_mail is not None:
        error_mail.finish(succeeded=True)


def _run(arguments: argparse.Namespace) -> None:
    if arguments.command == "build":
        from depot_trips_gtfs.bkv.build import build_and_upload

        build_and_upload(arguments.gtfs, arguments.sheets, arguments.out_dir, arguments.upload)

    elif arguments.command == "realtime":
        from depot_trips_gtfs.bkv.realtime import realtime_config
        from depot_trips_gtfs.realtime.server import make_once, serve

        config = realtime_config()
        if arguments.once:
            arguments.once.write_bytes(asyncio.run(make_once(config)))
        else:
            serve(config, arguments.host, arguments.port)

    elif arguments.command == "prune-passed-stops":
        from depot_trips_gtfs.bkv.realtime import prune_passed_stops

        prune_passed_stops()

    elif arguments.command == "review-paths":
        from depot_trips_gtfs.bkv.review import review_paths

        review_paths(arguments.gtfs, arguments.sheet, arguments.out)

    elif arguments.command == "resolve-shape-hops":
        from depot_trips_gtfs.bkv.resolve_shape_hops import resolve_shape_hops

        resolve_shape_hops(arguments.pbf)

    elif arguments.command == "verify-paths":
        from depot_trips_gtfs.bkv.verify import verify_paths

        verify_paths(arguments.gtfs, arguments.sheet, arguments.observed_gtfs, arguments.snapshots, arguments.out)

    elif arguments.command == "foi":
        from depot_trips_gtfs.bkv.foi import run_foi

        run_foi(arguments.gtfs, arguments.dry_run)
