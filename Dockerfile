# syntax=docker/dockerfile:1

# Stage 1: build the self-contained Rust palier-server binary (pure Rust, zero JS build chain).
FROM rust:1.95-slim-bookworm AS rust-builder
WORKDIR /build

COPY server/ ./server/

ENV RUSTFLAGS="--remap-path-prefix=/usr/local/cargo=/cargo --remap-path-prefix=/root=/build --remap-path-prefix=/build/server=/src"
RUN cargo build --release --locked --manifest-path server/Cargo.toml

# Stage 2: minimal Python runtime with the compiled palier-server binary.
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PALIER_SERVER=/usr/local/bin/palier-server

RUN groupadd --gid 1000 palier \
    && useradd --uid 1000 --gid palier --create-home --shell /usr/sbin/nologin palier

WORKDIR /opt/palier
COPY pyproject.toml README.md LICENSE hatch_build.py ./
COPY server/Cargo.toml server/Cargo.lock ./server/
COPY server/web/ ./server/web/
COPY assets/studio/ ./assets/studio/
COPY brand/favicon.svg brand/palier-wordmark-ink.svg ./brand/
COPY python/ ./python/
COPY tools/native/docker_healthcheck.py /usr/local/bin/palier-healthcheck

RUN --mount=type=bind,from=rust-builder,source=/build/server/target/release/palier-server,target=/tmp/palier-server \
    PALIER_PREBUILT_SERVER=/tmp/palier-server pip install --no-cache-dir ".[data]" \
    && rm -rf /opt/palier/python /opt/palier/pyproject.toml /opt/palier/README.md /opt/palier/LICENSE /opt/palier/hatch_build.py /opt/palier/server /opt/palier/assets /opt/palier/brand \
    && chmod 755 /usr/local/bin/palier-healthcheck \
    && printf '#!/bin/sh\nset -eu\nif [ "$#" -eq 0 ]; then\n  exec palier run --host "${HOST:-0.0.0.0}" --port "${PORT:-8600}" "${APP:-app.py}"\nfi\nexec palier "$@"\n' > /usr/local/bin/palier-entrypoint \
    && chmod 755 /usr/local/bin/palier-entrypoint

RUN ln -s "$(python -c 'from pathlib import Path; import palier; print(Path(palier.__file__).parent / "bin/palier-server")')" "$PALIER_SERVER" \
    && test -x "$PALIER_SERVER"

WORKDIR /app
RUN chown palier:palier /app

USER palier
EXPOSE 8600

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "/usr/local/bin/palier-healthcheck"]

ENTRYPOINT ["/usr/local/bin/palier-entrypoint"]
CMD []
