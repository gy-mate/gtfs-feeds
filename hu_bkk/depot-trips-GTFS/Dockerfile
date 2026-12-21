# gtfsclean, which Transitous parses every feed with: built from source, as its release is for amd64 only.
FROM golang:1.27-trixie AS gtfsclean
RUN go install github.com/public-transport/gtfsclean@013af793337b759e782c3f8919e0b535cb702944

# A Java runtime for MobilityData's GTFS validator.
FROM eclipse-temurin:25-jre AS java

FROM ghcr.io/astral-sh/uv:python3.15-trixie-slim

# The build checks the zip with both before uploading it (feed_checks.py).
COPY --from=gtfsclean /go/bin/gtfsclean /usr/local/bin/gtfsclean
COPY --from=java /opt/java/openjdk /opt/java/openjdk
ADD --checksum=sha256:59616efa88ea0abe83feb00bc961f925e7ac6ea5629bf5e0ca8a1cc6cc4e2ccb \
    https://github.com/MobilityData/gtfs-validator/releases/download/v9.0.1/gtfs-validator-9.0.1-cli.jar \
    /opt/gtfs-validator/gtfs-validator-cli.jar
RUN printf '#!/bin/sh\nexec /opt/java/openjdk/bin/java -Xmx512m -jar /opt/gtfs-validator/gtfs-validator-cli.jar "$@"\n' \
        > /usr/local/bin/gtfs-validator \
    && chmod 755 /usr/local/bin/gtfs-validator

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
