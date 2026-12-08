FROM ghcr.io/astral-sh/uv:python3.15-trixie-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy

# Dependencies first, so a source change does not re-resolve them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8000

# The hourly build runs the same image with `depot-trips-gtfs BKV build --upload`.
CMD ["depot-trips-gtfs", "BKV", "realtime"]
