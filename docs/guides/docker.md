# Running Zima Blue CLI in Docker (No systemd)

This guide explains how to run the unified `zima serve --foreground` gateway inside a lightweight, systemd-free Docker container with automatic zombie process reaping, built-in `HEALTHCHECK`, graceful `SIGTERM` shutdown, and persistent `ZIMA_HOME` storage.

## Architecture Highlights

- **No `systemd` required**: The official [`Dockerfile`](../../Dockerfile) builds a multi-stage `python:3.12-slim` image with [`tini`](https://github.com/krallin/tini) as PID 1 and runs as a non-root `zima` user.
- **Two-layer zombie prevention**:
  1. `tini` (PID 1) immediately reaps detached orphan grandchildren (`zima.execution.background_runner` and external Agent CLIs) and forwards `SIGTERM` cleanly to `zima serve`.
  2. Zima's main gateway process runs non-blocking child reapers for its direct children (event-woken adaptive reaping in `zima/webhook/server.py` and heartbeat reaping in `DaemonScheduler`), preventing `<defunct>` accumulation even outside `tini`.
- **Zero-extra-dependency `HEALTHCHECK`**: The container runs `python -m zima.serve.healthcheck`, which reuses Zima's loopback `GET /health` probe (`http_health_check`, bypassing `HTTP_PROXY` and validating `"service": "zima-serve"`). Combined with `--restart unless-stopped`, Docker replaces `systemd` for crash recovery.

## 1. Build the Image

From the repository root:

```bash
docker build -t zima-blue-cli:local .
```

If you plan to bind-mount a host directory whose owner UID/GID differs from `1000:1000`, pass build arguments so the container `zima` user matches your host user:

```bash
docker build \
  --build-arg ZIMA_UID="$(id -u)" \
  --build-arg ZIMA_GID="$(id -g)" \
  -t zima-blue-cli:local .
```

## 2. Run with Docker Compose

Copy the example environment file and populate your secrets:

```bash
cp examples/docker/.env.example examples/docker/.env
# Edit examples/docker/.env: set ZIMA_WEBHOOK_SECRET, SMEE_URL, and ZIMA_PJOB
docker compose -f examples/docker/docker-compose.yml up -d --build
```

Inspect container health and logs:

```bash
docker inspect --format '{{.State.Health.Status}}' zima-gateway
docker compose -f examples/docker/docker-compose.yml logs -f
```

## 3. Networking Modes

### Mode A: `smee.io` Relay (Default, Zero Exposed Ports)

Keep `ZIMA_SERVE_HOST=127.0.0.1` (default) and pass `--smee-url https://smee.io/<channel>`. The smee forwarder runs inside the same container and delivers events to `http://127.0.0.1:$ZIMA_SERVE_PORT/webhook`, so no inbound port needs to be published on the host.

### Mode B: Direct Webhook Delivery (Host Loopback / Reverse Proxy)

When placing a reverse proxy (e.g., Caddy or Nginx) in front of the container or sending webhooks from the host:

1. Set `ZIMA_SERVE_HOST=0.0.0.0` and `ZIMA_WEBHOOK_SECRET=<strong-secret>`.
2. Publish the port bound to host loopback (`-p 127.0.0.1:8765:8765`).

Security guarantees when binding `0.0.0.0`:
- `zima serve` **rejects** `--allow-no-secret` on any non-loopback bind host (HMAC-SHA256 verification is mandatory).
- `POST /shutdown` rejects all non-loopback client IPs and browser CSRF headers with `403 Forbidden`.
- `GET /health` requires a loopback `Host` header (`127.0.0.1` / `localhost` / `[::1]`) to prevent DNS rebinding.

## 4. `ZIMA_HOME` Persistence and Secrets

- The image sets `ZIMA_HOME=/data/.zima` and declares `VOLUME ["/data/.zima"]`.
- Mount either a named volume (`zima_home:/data/.zima`) or a host bind mount (`~/.zima:/data/.zima`) so `configs/`, `history/`, `logs/`, and `serve/` persist across container restarts and image upgrades.
- Always inject `ZIMA_WEBHOOK_SECRET` and model provider keys via environment variables (`--env-file`, Compose `env_file`, or Docker secrets). Never bake secrets into images or pass `--secret` on the command line.

## 5. Graceful Shutdown (`docker stop`)

When `docker stop` runs, Docker sends `SIGTERM` to PID 1 (`tini`), which forwards it to `zima serve --foreground`. Zima drains in-flight HTTP requests (up to 5s), stops any hosted `DaemonScheduler` (up to 20s for active PJobs), and exits with code `0`.

- For webhook-only gateways, shutdown typically finishes in under 1 second.
- When co-hosting `--schedule`, set `stop_grace_period: 30s` (or `docker stop -t 30`) so active scheduled PJobs can finish cleanup before Docker escalates to `SIGKILL`.

## 6. External Agent CLIs and Credentials Best Practices

The official base image stays intentionally minimal (pure Python + `tini` + `ca-certificates` + `procps`) and does **not** bundle Node.js, `gh`, `git`, or third-party Agent CLIs (`claude`, `pi`, `kimi`, `agy`).

To run real Agent CLIs inside containers, derive a thin image from the official image rather than mutating a running container:

```dockerfile
FROM zima-blue-cli:local

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl \
    && rm -rf /var/lib/apt/lists/*
# Install gh CLI, Node.js, and your chosen Agent CLI here (claude / pi / kimi / etc.)
USER zima
```

Mount read-only user credentials at runtime when needed:

- Git identity: `-v ~/.gitconfig:/home/zima/.gitconfig:ro`
- GitHub CLI auth: `-v ~/.config/gh:/home/zima/.config/gh:ro` (or inject `GH_TOKEN`)
- Agent CLI state/config: mount the corresponding CLI config directory (e.g., `~/.claude` or `~/.pi`) with least-privilege permissions.
