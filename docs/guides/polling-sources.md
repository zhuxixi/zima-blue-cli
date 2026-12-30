# Pull Polling Event Sources & Cross-Language Plugin Guide

Zima Blue CLI supports two symmetric inbound event models that share the same `EventLedger`, `RouteEngine`, `Ticket`/`Mandate` authorization boundary, and `DispatchWorker` execution queue:

- **Push (`EventSource`)**: Passive HTTP webhooks (`POST /webhook` and `POST /webhook/<source>`).
- **Pull (`PollingSource`)**: Active scheduled polling with persistent checkpoint cursors (`source_cursors` in `ZIMA_HOME/events.db`), exponential failure backoff, and per-source fault isolation.

Pull sources can be implemented either as **in-process Python entry-point plugins** (`zima.polling_sources`), as **out-of-process executables in any language** (Go, Node.js, Java, Rust, Shell, Python) using the **CLI/stdio JSONL v1** protocol, or as **private Git repository plugins** managed via `zima plugin init/install` (see [`docs/guides/plugins.md`](plugins.md)).

---

## 1. Declarative Configuration (`kind: Source`)

Each Pull source instance is configured as a YAML file under `$ZIMA_HOME/configs/sources/<code>.yaml` (`apiVersion: zima.io/v1`, `kind: Source`).

The `metadata.code` value is the canonical `source_name` used in:
- `EventEnvelope.source` (matched by `Route.spec.match.source`)
- `source_cursors.source_name` in `events.db`
- `GET /health` (`pollers.<source_name>`) and `zima ui` (`Gateway & Sources` panel)

### Python Plugin Example (`driver: plugin`)

```yaml
apiVersion: zima.io/v1
kind: Source
metadata:
  code: local-tickets
  name: "Local Ticket Feed"
  description: "Poll incremental JSONL records from a local file"
spec:
  enabled: true
  driver: plugin
  plugin: file-jsonl
  intervalSeconds: 15
  timeoutSeconds: 30
  maxEventsPerPoll: 200
  backoffBaseSeconds: 5
  backoffMaxSeconds: 300
  config:
    path: /var/lib/tickets/events.jsonl
```

### Cross-Language CLI Plugin Example (`driver: cli`)

```yaml
apiVersion: zima.io/v1
kind: Source
metadata:
  code: jira-ops
  name: "Internal Jira Poller"
spec:
  enabled: true
  driver: cli
  command:
    - /usr/local/bin/zima-jira-poller
    - --project
    - OPS
  cwd: /opt/zima-plugins
  intervalSeconds: 30
  timeoutSeconds: 20
  maxEventsPerPoll: 200
  maxOutputBytes: 4194304
  backoffBaseSeconds: 5
  backoffMaxSeconds: 300
  config:
    base_url: https://jira.internal.example
    jql: "project = OPS ORDER BY updated ASC"
```

### Guardrail Defaults and Limits

| Field | Default | Allowed Range | Purpose |
| :--- | :--- | :--- | :--- |
| `intervalSeconds` | `30` | `0.1 .. 86400` | Delay between successful idle polls |
| `timeoutSeconds` | `30` | `0.1 .. 3600` | Wall-clock timeout per poll; triggers process-tree kill |
| `maxEventsPerPoll` | `200` | `1 .. 5000` | Hard cap on events accepted in one batch (fail-closed) |
| `maxOutputBytes` | `4194304` (4 MiB) | `1024 .. 33554432` | Hard cap on CLI plugin stdout bytes (fail-closed) |
| `backoffBaseSeconds` | `5` | `0.1 .. 3600` | Initial exponential backoff on failure |
| `backoffMaxSeconds` | `300` | `backoffBaseSeconds .. 86400` | Maximum backoff ceiling |

---

## 2. Cross-Language CLI / stdio JSONL v1 Protocol

Zima launches `spec.command` directly via `shell=False` in its own process group (`start_new_session=True` on POSIX; `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` on Windows).

### Input (Zima → Plugin)

Zima writes a single-line UTF-8 JSON object to `stdin` and immediately closes `stdin` (EOF):

```json
{
  "protocol_version": 1,
  "source": "jira-ops",
  "cursor": "2026-12-27T08:00:00Z#1234",
  "config": {
    "base_url": "https://jira.internal.example"
  },
  "max_events": 200
}
```

Convenience environment variables are also set (for simple scripts):
- `ZIMA_POLL_PROTOCOL_VERSION=1`
- `ZIMA_POLL_SOURCE=<source_name>`
- `ZIMA_POLL_MAX_EVENTS=<max_events>`
- `ZIMA_POLL_CURSOR=<cursor>` (unset when `cursor` is `null`; read `stdin` JSON to distinguish `null` from `""`)

**Security boundary**: Zima unconditionally strips gateway-only secrets (`ZIMA_WEBHOOK_SECRET`) and nested context variables (`ZIMA_THREAD_*`, `ZIMA_MANDATE_*`, `ZIMA_TICKET_*`) before spawning the plugin process.

### Output (Plugin → Zima)

The plugin writes newline-delimited UTF-8 JSON objects (**JSONL**) to `stdout`. Blank lines are ignored. Every non-empty line must contain `"type"`:

1. **Event frame** (`0..max_events` lines):
   ```json
   {
     "type": "event",
     "event": {
       "source": "jira-ops",
       "event_type": "issue.updated",
       "thread_key": "jira:OPS-123",
       "actor": "alice",
       "idempotency_key": "jira-ops:OPS-123:rev-9",
       "occurred_at": "2026-12-27T08:15:00Z",
       "payload": {
         "issue_key": "OPS-123",
         "summary": "Database replication lag"
       },
       "raw_payload": {
         "id": "10042"
       }
     }
   }
   ```
   - Required inside `event`: `event_type`, `thread_key`, `actor`, `idempotency_key`.
   - `source` is optional (defaults to the configured `source_name`). If present, it **must** match the configured `source_name` — cross-source spoofing is rejected fail-closed.
   - `occurred_at` defaults to current UTC if omitted; when provided, it must be timezone-aware ISO-8601.
   - `event_id` and `received_at` are assigned by Zima if omitted.

2. **Cursor frame** (`0..1` line, recommended at the end of stdout):
   ```json
   {
     "type": "cursor",
     "cursor": "2026-12-27T08:15:00Z#1235",
     "has_more": false
   }
   ```
   - Omitting the `cursor` frame preserves the previous cursor unchanged.
   - Emitting `"cursor": null` explicitly resets the stored cursor to `NULL`.
   - Emitting more than one `cursor` frame fails the entire batch.
   - Setting `"has_more": true` hints the scheduler to poll again after `min(1s, intervalSeconds)` instead of waiting the full idle interval.

3. **Diagnostics (`stderr`) and Exit Code**:
   - Write operational diagnostics to `stderr` (Zima captures up to 64 KiB, redacts credentials, and logs it).
   - Exit `0` to commit the batch. Any **non-zero exit code** discards the entire batch (no events written, cursor unchanged) and triggers exponential backoff.

### Safety Guardrails

- **Timeout & process-tree cleanup**: Exceeding `timeoutSeconds` or receiving gateway `SIGTERM` / `POST /shutdown` terminates the entire plugin process group (`terminate_process(..., tree=True)` on POSIX `killpg` / Windows `taskkill /T`).
- **Byte & event caps**: Exceeding `maxOutputBytes` aborts and kills the plugin immediately; exceeding `maxEventsPerPoll` rejects the entire batch fail-closed.

---

## 3. Writing a Python Entry-Point Plugin (`zima.polling_sources`)

Subclass `zima.sources.PollingSource` and register an entry point under `zima.polling_sources`:

```python
from __future__ import annotations

import threading
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.polling import PollBatch, PollingSource


class MyPollingSource(PollingSource):
    @property
    def name(self) -> str:
        return "my-poller"

    def poll(
        self,
        cursor: Optional[str],
        config: Mapping[str, Any],
        *,
        max_events: int = 200,
        stop_event: Optional[threading.Event] = None,
    ) -> PollBatch:
        source_name = str(config.get("_source_name") or self.name)
        event = EventEnvelope.create(
            source=source_name,
            event_type="item.created",
            thread_key="my-poller:item-1",
            actor="bot",
            idempotency_key=f"{source_name}:item-1",
            occurred_at=now_utc_iso(),
            payload={"note": "hello"},
        )
        return PollBatch(events=[event], next_cursor="item-1", cursor_provided=True)
```

Declare the entry point in your plugin package's `pyproject.toml`:

```toml
[project.entry-points."zima.polling_sources"]
my-poller = "my_pkg.poller:MyPollingSource"
```

See `zima/sources/file_jsonl.py` for the built-in `file-jsonl` reference plugin.

---

## 4. Checkpoint, Restart Recovery, and Deduplication Semantics

1. Events fetched in a poll batch are validated first, then written to `EventLedger` (`events.db: events`) and evaluated by `RouteEngine` / `TicketStore` / `DispatchWorker`.
2. `source_cursors.cursor` is advanced **only after** every event in the batch is durably recorded and dispatched without storage error.
3. If the gateway crashes before the cursor is persisted, the next startup resumes from the previous cursor. Any re-fetched events are deduplicated by `EventLedger` (`idempotency_key` unique index) and by `webhook_dispatches` (`(event_id, pjob_code)`), ensuring at-least-once fetch with zero duplicate PJob executions.
4. Repeated failures leave `cursor` unchanged, increment `consecutive_errors`, persist redacted `last_error` and `next_poll_at`, and isolate the failing source from other sources and `/health`.

---

## 5. CLI Operations & Observability

```bash
# List Push sources, Pull plugins, and configured Pull sources + cursors
zima source list

# Inspect one Pull source and its persisted cursor / backoff state
zima source show ticket-feed

# Validate one or all Pull source YAML configs
zima source validate

# Dry-run a single poll (zero DB writes, zero cursor advance, zero dispatch)
zima source poll ticket-feed --dry-run

# Manually reset or override a persisted cursor (clears error backoff)
zima source reset-cursor ticket-feed
zima source reset-cursor ticket-feed --cursor "offset:0"

# Run inside the unified gateway alongside declarative routes and dispatch queue
zima serve --foreground \
  --poll-source ticket-feed \
  --route ticket-feed-route \
  --max-concurrency 2 \
  --allow-no-secret
```

Live poller metrics (`cursor`, `last_poll_at`, `last_success_at`, `consecutive_errors`, `next_poll_at`, `last_error`, `status`) are exposed under `GET /health` (`pollers`) and rendered directly in the `Gateway & Sources` panel of `zima ui`.
