# Host OS Autostart Service Guide (`zima service`)

This guide covers running the unified `zima serve --foreground` gateway with host-level autostart and crash recovery on **Linux (`systemd --user`)** and **macOS (`launchd` LaunchAgent)** using the thin `zima service` wrapper commands.

> **Zero-interference guarantee**: `zima service` defaults to independent service names (`zima-serve.service` on Linux, `io.zima.serve.plist` on macOS) and explicitly refuses to overwrite or manage the legacy hand-maintained `zima-webhook.service`. If you do not migrate, your existing `zima-webhook.service` continues running untouched.

## 1. Unified `0600` Environment File (`~/.zima/serve.env`)

Instead of hardcoding mutable nvm Node paths or embedding secrets inside service files, both platforms share a single `KEY=VALUE` environment file at `$ZIMA_HOME/serve.env` (default `~/.zima/serve.env`, mode `0600`):

- **Linux (`systemd --user`)** injects variables natively via `EnvironmentFile=...`.
- **macOS (`launchd`)** passes `--env-file <path>` to `zima serve --foreground`, avoiding plaintext secrets inside `.plist` files and avoiding shell wrappers.

Create or edit `~/.zima/serve.env` and lock permissions to `0600`:

```bash
mkdir -p ~/.zima
cat << 'EOF' > ~/.zima/serve.env
ZIMA_WEBHOOK_SECRET=replace-with-strong-webhook-secret
# Keep stable tool directories here rather than hardcoding nvm versions in unit files:
PATH=/home/alice/.local/bin:/usr/local/bin:/usr/bin:/bin
EOF
chmod 600 ~/.zima/serve.env
```

`zima service install` and `zima serve --foreground --env-file` fail closed on POSIX if `serve.env` grants any group or other permissions (`mode & 0o077 != 0`).

## 2. Linux (`systemd --user`)

### Preview the unit file

```bash
zima service render \
  --platform linux \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job \
  --repo zhuxixi/zima-blue-cli
```

The rendered unit (`~/.config/systemd/user/zima-serve.service`) invokes `zima serve --foreground`, configures `EnvironmentFile=`, `Restart=on-failure`, `RestartSec=5`, and `TimeoutStopSec=35`.

### Install, check status, and view logs

```bash
zima service install \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job \
  --repo zhuxixi/zima-blue-cli

# Keep user services alive after logout (one-time per host)
sudo loginctl enable-linger "$USER"

zima service status
journalctl --user -u zima-serve.service -f
```

### Update or uninstall

- To overwrite an existing `zima-serve.service`, pass `--force` (without `--force`, `install` refuses to clobber existing unit files).
- To remove the managed unit (while preserving `~/.zima/serve.env` and `~/.zima/configs/`):

```bash
zima service uninstall
```

## 3. macOS (`launchd` LaunchAgent)

### Preview and install

```bash
zima service render \
  --platform macos \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job \
  --repo zhuxixi/zima-blue-cli

zima service install \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job \
  --repo zhuxixi/zima-blue-cli
```

This writes `~/Library/LaunchAgents/io.zima.serve.plist` (`RunAtLoad=true`, `KeepAlive={"SuccessfulExit": false}`, `ThrottleInterval=5`, `ExitTimeOut=35`), loads it via `launchctl bootstrap gui/$(id -u) ...`, and writes stdout/stderr logs to `~/.zima/serve/service.log`.

### Status, logs, and uninstall

```bash
zima service status
tail -f ~/.zima/serve/service.log
zima service uninstall
```

## 4. Zero-Downtime Migration from Legacy `zima-webhook.service`

If you currently run a hand-maintained Linux `~/.config/systemd/user/zima-webhook.service` (`zima webhook-server`), follow this checklist to switch cleanly to `zima-serve.service` without losing in-flight Code Review jobs or breaking rollback:

### Step 1: Verify no in-flight CR jobs are running

```bash
zima pjob ps
```

Wait until all active CR PJobs finish before stopping the legacy service.

### Step 2: Prepare `~/.zima/serve.env` with `0600` permissions

Copy your existing `ZIMA_WEBHOOK_SECRET` (for example from `~/.zima/configs/webhook.env`) and your required `PATH` entries (such as `~/.local/bin`, Node/Agent CLI bin directories, `gh`) into `~/.zima/serve.env`, then enforce permissions:

```bash
chmod 600 ~/.zima/serve.env
```

### Step 3: Render and audit the new unit (read-only)

```bash
zima service render \
  --platform linux \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job --repo zhuxixi/zima-blue-cli \
  --schedule daily-schedule
```

Confirm that:
- `EnvironmentFile=` points to your `0600` `~/.zima/serve.env`.
- All `--pjob` / `--repo` pairs match your existing `zima-webhook.service` flags.
- The service name is `zima-serve.service` (not `zima-webhook.service`).

### Step 4: Optional dry-run rehearsal on an alternate port

Before touching `zima-webhook.service` on port `8765`, verify `zima serve --foreground` with your new `serve.env` on a temporary port (for example `8766`):

```bash
zima serve --foreground --env-file ~/.zima/serve.env --port 8766 --pjob zima-pi-cr-job
# In a second terminal:
curl -sS http://127.0.0.1:8766/health
# Stop the rehearsal with Ctrl+C
```

### Step 5: Switch over on port `8765`

```bash
# 1. Stop and disable legacy service (unit file stays on disk as instant rollback)
systemctl --user disable --now zima-webhook.service

# 2. Install and start the new managed zima-serve.service
zima service install \
  --smee-url https://smee.io/YOUR_CHANNEL \
  --pjob zima-pi-cr-job --repo zhuxixi/zima-blue-cli

# 3. Verify both OS service registration and live /health
zima service status
```

### Instant Rollback (if ever needed)

Because `zima service` never touches `zima-webhook.service`, rolling back takes two commands:

```bash
zima service uninstall
systemctl --user enable --now zima-webhook.service
systemctl --user status zima-webhook.service
```

## 5. Windows and Containers

- **Windows**: `zima service install/uninstall/status` is not supported on Windows. Use the built-in self-hosted background gateway (`zima serve start` / `status` / `stop`) or run the official Docker image.
- **Docker (no systemd)**: See [docs/guides/docker.md](docker.md) for running `zima serve --foreground` inside a lightweight `tini`-based container.
