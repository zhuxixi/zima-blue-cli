# syntax=docker/dockerfile:1

# Lightweight, systemd-free Docker image for Zima Blue CLI (#313).
# Uses tini as PID 1 for orphan zombie reaping and clean SIGTERM forwarding
# to `zima serve --foreground`.

FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml README.md LICENSE ./
COPY zima ./zima

RUN pip install --no-cache-dir .


FROM python:3.12-slim AS runtime

ARG ZIMA_UID=1000
ARG ZIMA_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    ZIMA_HOME="/data/.zima" \
    ZIMA_SERVE_PORT="8765"

# Install minimal runtime utilities only (no systemd):
# - tini: PID 1 orphan reaper + SIGTERM forwarder
# - ca-certificates: TLS verification for smee.io and API calls
# - procps: `ps` for container process inspection and troubleshooting
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        procps \
        tini \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid "${ZIMA_GID}" zima \
    && useradd --uid "${ZIMA_UID}" --gid zima --create-home --shell /bin/bash zima \
    && mkdir -p /data/.zima /workspace \
    && chown -R zima:zima /data /workspace

COPY --from=builder /opt/venv /opt/venv

WORKDIR /workspace
USER zima

VOLUME ["/data/.zima"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/opt/venv/bin/python", "-m", "zima.serve.healthcheck"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["zima", "serve", "--foreground"]
