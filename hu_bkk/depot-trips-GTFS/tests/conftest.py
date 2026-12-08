import itertools
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import URL, Engine, create_engine

ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"

# The production database's image; the tests that need PostgreSQL get a throwaway container of it.
POSTGRES_IMAGE = "postgres:18"
POSTGRES_PASSWORD = "throwaway"
POSTGRES_START_SECONDS = 60
_database_numbers = itertools.count(1)


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[URL]:
    """A PostgreSQL server in a container that lives as long as the test session; skips without Docker."""
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker isn't running, so there is no PostgreSQL to test against")

    container = subprocess.run(
        ["docker", "run", "--detach", "--rm", "--env", f"POSTGRES_PASSWORD={POSTGRES_PASSWORD}"]
        + ["--publish", "127.0.0.1::5432", POSTGRES_IMAGE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    try:
        port_line = subprocess.run(
            ["docker", "port", container, "5432/tcp"], capture_output=True, text=True, check=True
        ).stdout
        url = URL.create(
            "postgresql+psycopg",
            username="postgres",
            password=POSTGRES_PASSWORD,
            host="127.0.0.1",
            port=int(port_line.splitlines()[0].rsplit(":", 1)[1]),
            database="postgres",
        )
        _wait_until_ready(url)

        yield url
    finally:
        subprocess.run(["docker", "rm", "--force", container], capture_output=True)


@pytest.fixture
def postgres_engine(postgres_server: URL) -> Iterator[Engine]:
    """An empty database of its own for one test, on the session's server."""
    name = f"test_{next(_database_numbers)}"
    with psycopg.connect(_libpq(postgres_server), autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))

    engine = create_engine(postgres_server.set(database=name))

    yield engine

    engine.dispose()


def _wait_until_ready(url: URL) -> None:
    deadline = time.monotonic() + POSTGRES_START_SECONDS
    while True:
        try:
            with psycopg.connect(_libpq(url), connect_timeout=2):
                return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise

            time.sleep(0.5)


def _libpq(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


@pytest.fixture(autouse=True)
def example_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs with .env.example's example settings, as a shell would load them, and nothing else of .env."""
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        if not separator or line.lstrip().startswith("#"):
            continue

        monkeypatch.setenv(name.strip(), value.strip().strip('"'))
