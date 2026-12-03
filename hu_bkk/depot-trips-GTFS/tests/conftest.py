from pathlib import Path

import pytest

ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"


@pytest.fixture(autouse=True)
def example_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs with .env.example's example settings, as a shell would load them, and nothing else of .env."""
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        if not separator or line.lstrip().startswith("#"):
            continue

        monkeypatch.setenv(name.strip(), value.strip().strip('"'))
