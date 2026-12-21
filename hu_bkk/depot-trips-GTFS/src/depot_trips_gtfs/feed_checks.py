"""Checks a GTFS zip with the tools its consumers run on it, before it is uploaded: gtfsclean (Transitous parses every
feed with it, and drops a feed it can't parse) and MobilityData's GTFS validator. The image puts both on PATH."""

import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

GTFSCLEAN = "gtfsclean"
GTFS_VALIDATOR = "gtfs-validator"
# How much of a failing tool's output an error quotes: the message is in the last lines.
QUOTED_OUTPUT_LINES = 6
CHECK_TIMEOUT_SECONDS = 10 * 60


def feed_errors(zip_path: Path) -> list[str]:
    """What keeps the zip from being uploaded: gtfsclean failing to read it, the validator's ERROR notices, or a
    missing tool. The validator's warnings and infos are only logged."""
    errors = []
    with tempfile.TemporaryDirectory() as work:
        work_dir = Path(work)
        errors += _gtfsclean_errors(zip_path, work_dir)
        errors += _validator_errors(zip_path, work_dir / "validator")

    return errors


def _gtfsclean_errors(zip_path: Path, work_dir: Path) -> list[str]:
    if shutil.which(GTFSCLEAN) is None:
        return [f"{GTFSCLEAN} isn't installed, so the feed can't be checked"]

    result = subprocess.run(
        [GTFSCLEAN, str(zip_path), "--check-null-coords", "--keep-additional-fields"]
        + ["--output", str(work_dir / "clean.zip")],
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode == 0:
        return []

    output = [line for line in (result.stdout + result.stderr).splitlines() if line.strip()]

    return [f"gtfsclean can't read the feed: {' / '.join(output[-QUOTED_OUTPUT_LINES:])}"]


def _validator_errors(zip_path: Path, report_dir: Path) -> list[str]:
    if shutil.which(GTFS_VALIDATOR) is None:
        return [f"{GTFS_VALIDATOR} isn't installed, so the feed can't be checked"]

    result = subprocess.run(
        [GTFS_VALIDATOR, "--input", str(zip_path), "--output_base", str(report_dir)]
        + ["--country_code", "hu", "--quiet", "--skip_validator_update"],
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
        check=False,
    )
    report_path = report_dir / "report.json"
    if result.returncode != 0 or not report_path.exists():
        output = (result.stdout + result.stderr).strip().splitlines()[-QUOTED_OUTPUT_LINES:]
        return [f"The GTFS validator failed (exit {result.returncode}): {' / '.join(output)}"]

    errors = []
    for notice in json.loads(report_path.read_text(encoding="utf-8")).get("notices", []):
        summary = f"{notice['code']} ×{notice.get('totalNotices', 1)}"
        if notice.get("severity") == "ERROR":
            sample = (notice.get("sampleNotices") or [{}])[0]
            errors.append(f"GTFS validator: {summary}, e.g. {json.dumps(sample, ensure_ascii=False)}")
        else:
            logger.info("GTFS validator %s: %s", notice.get("severity", "").lower(), summary)

    return errors
