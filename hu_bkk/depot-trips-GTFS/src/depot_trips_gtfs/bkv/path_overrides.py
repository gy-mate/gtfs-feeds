"""Where BKV's depot runs' path decisions are kept: paths.yaml, beside the code."""

from pathlib import Path

PATHS_FILE = Path(__file__).with_name("paths.yaml")
