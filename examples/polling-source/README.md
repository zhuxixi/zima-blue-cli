# Pull Polling Event Source Example (`CLI/stdio JSONL v1`)

This example demonstrates onboarding a Pull-only internal ticket system using an external script (`poll-tickets.py`) that has **zero Python dependency on Zima**. The script can be rewritten in Go, Node.js, Java, Rust, or Shell as long as it implements the same stdin JSON / stdout JSONL contract.

## Config Files

Copy these YAML files into your `ZIMA_HOME/configs/` directories (default `~/.zima/configs/`), updating the absolute path to `poll-tickets.py` in `source.yaml`:

- `source.yaml` → `~/.zima/configs/sources/ticket-feed.yaml`
- `route.yaml` → `~/.zima/configs/routes/ticket-feed-route.yaml`
- `agent.yaml` → `~/.zima/configs/agents/ticket-triage-agent.yaml`
- `workflow.yaml` → `~/.zima/configs/workflows/ticket-triage-workflow.yaml`
- `pjob.yaml` → `~/.zima/configs/pjobs/ticket-triage-pjob.yaml`

## Create Sample Feed Data

```bash
cat <<'EOF' > /tmp/zima-demo-tickets.json
[
  {
    "id": 101,
    "key": "OPS-101",
    "title": "High disk usage on worker-3",
    "severity": "high",
    "actor": "alice",
    "occurred_at": "2026-12-27T08:00:00Z"
  }
]
EOF
```

## Validate and Dry-Run Locally

```bash
zima source validate ticket-feed
zima source poll ticket-feed --dry-run
```

`--dry-run` invokes the external plugin, validates every `EventEnvelope` and cursor frame, and prints the summary **without writing to `events.db`, advancing the cursor, or dispatching PJobs**.

## Run Inside the Unified Gateway

```bash
zima serve --foreground \
  --poll-source ticket-feed \
  --route ticket-feed-route \
  --max-concurrency 2 \
  --allow-no-secret \
  --port 8765
```

Inspect live cursors, events, and routing decisions:

```bash
zima source list
zima events list --source ticket-feed
curl -s http://127.0.0.1:8765/health | python3 -m json.tool
```

See [docs/guides/polling-sources.md](../../docs/guides/polling-sources.md) for the full protocol specification and Python `zima.polling_sources` plugin guide.
