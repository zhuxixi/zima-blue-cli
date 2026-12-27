# Universal Event Projection & Cross-Channel Ticket Correlation Contract (`zima.semantic/v1`)

Zima Blue CLI defines a channel-agnostic, CloudEvents-inspired semantic contract (`zima.semantic/v1`) so Push (`EventSource`) and Pull (`PollingSource`) plugins from any internal system (Jira, custom ticketing, alerting, IM, GitHub) produce structured, human- and AI-friendly Thread/Ticket projections and safely correlate cross-channel threads into unified Tickets.

---

## 1. Envelope Compatibility & Field Placement

All top-level `EventEnvelope` routing and idempotency headers stay **100% unchanged**:
`event_id`, `source`, `event_type`, `thread_key`, `actor`, `idempotency_key`, `occurred_at`, `received_at`, `payload`, `raw_payload`.

Standard semantic fields are **optional** and may be placed in either of two positions:
1. **Preferred (`payload.semantic`)**: A dedicated sub-object inside `payload` with `"schema": "zima.semantic/v1"`, keeping domain-specific business attributes cleanly separated.
2. **Flat compatibility (`payload.<field>`)**: When `payload.semantic` is absent, Zima extracts matching standard field names from top-level `payload` keys.

Full upstream business records remain preserved verbatim in `raw_payload`.

### Standard Semantic Fields

| Field | Type | Constraints & Security Rules |
| :--- | :--- | :--- |
| `schema` | `string` | Optional inside `payload.semantic`; when set, must equal `"zima.semantic/v1"` |
| `title` | `string` | Single-line human subject (max 512 chars, no control chars) |
| `summary` | `string` | Short summary text (max 2048 chars) |
| `body_markdown` | `string` | Detailed Markdown body (max 64 KiB UTF-8; truncated to budget during projection) |
| `status` | `string` | Source lifecycle status such as `open`, `in_progress`, `firing`, `resolved` (max 64 chars) |
| `priority` | `string` | Severity/priority such as `p0`, `critical`, `high`, `medium`, `low` (max 64 chars) |
| `labels` | `string[]` | Tag list (max 50 items, each ≤ 64 chars) |
| `url` | `string` | Direct deep link back to source system; **only `http://` and `https://` URLs allowed** (`javascript:`, `data:`, `file:` rejected) |
| `attachments` | `object[]` | Read-only metadata descriptors (max 20 items): `{name, mime_type?, size_bytes?, url?}` (`url` must be `http://` or `https://`) |
| `correlation_keys` | `string[]` | Cross-channel business keys (max 20 items) matching `<namespace>:<identifier>` such as `jira:OPS-123` or `issue:org/repo#42` (namespace normalized to lowercase) |

### Example Event Payload

```json
{
  "source": "jira",
  "event_type": "issue.updated",
  "thread_key": "jira:OPS-123",
  "actor": "alice",
  "idempotency_key": "jira:OPS-123:rev-4",
  "occurred_at": "2026-12-27T12:00:00Z",
  "payload": {
    "semantic": {
      "schema": "zima.semantic/v1",
      "title": "Database replication lag on primary-eu-1",
      "summary": "Replica lag crossed 45s threshold after batch migration.",
      "body_markdown": "### Impact\nRead replicas in `eu-west-1` are lagging.\n\n### Next Step\nThrottle backfill worker.",
      "status": "in_progress",
      "priority": "high",
      "labels": ["database", "sev-2"],
      "url": "https://jira.internal.example/browse/OPS-123",
      "attachments": [
        {
          "name": "lag-graph.png",
          "mime_type": "image/png",
          "size_bytes": 48120,
          "url": "https://jira.internal.example/attachments/lag-graph.png"
        }
      ],
      "correlation_keys": [
        "jira:OPS-123",
        "issue:zhuxixi/zima-blue-cli#348"
      ]
    },
    "jira_project": "OPS"
  },
  "raw_payload": {
    "id": "10042",
    "key": "OPS-123"
  }
}
```

---

## 2. Cross-Channel Ticket Auto-Correlation (Fail-Closed Security Boundary)

When events from different channels (for example `github` and an internal `jira-ops` plugin) carry overlapping `correlation_keys`, Zima indexes them in `ticket_correlations` (`ZIMA_HOME/events.db`) and aggregates their threads under the same `Ticket`.

### Security Invariants

1. **Default `observe`-only linking & non-blocking auto-correlation**: Any new `thread_key` auto-correlated into a `Ticket` is linked strictly in **`observe`** mode (`linked_by="auto-correlate:<actor>"`) for read-only projection context. Auto-correlated observe links are separated from explicit operator-pinned `observe` links (`zima ticket link --mode observe`), so non-matching earlier events (for example `pull_request.opened`) never lock out subsequent authorized events (for example `pull_request.labeled`).
2. **Source-namespace isolation & anti-squatting**: On unverified or observe-only ingestion paths, Zima refuses to auto-link a `thread_key` whose prefix does not match the emitting `source` namespace (with `generic-webhook` aliasing `webhook`), refuses to auto-correlate events explicitly denied by a Route, registers only `source`-owned `correlation_keys` when auto-creating a Ticket, enforces a per-source cap (`100` open auto-created Tickets per source), and tags Tickets auto-created by unmatched sources as `untrusted_origin: true` (excluded from `autoCorrelateMode: authorize` lookups).
3. **No privilege downgrade or cross-ticket pollution**: Existing `authorize` links are never downgraded to `observe`, explicit operator `observe` links are never overwritten by auto-correlation, and incoming unverified events matching an existing `Ticket` do **not** append extra foreign `correlation_keys` onto that existing `Ticket`.
4. **Explicit fail-closed opt-in for `authorize` correlation**: Upgrading auto-correlation into an existing trusted correlated Ticket (created by an operator, an `authorize` route, or an `observe` route whose `match.source` is pinned, `allowAnyActor` is `false`, and the event's `actor` hits `allowedActors`) as `authorize` requires explicit route policy in `Route.spec.auth`:
   ```yaml
   spec:
     match:
       source: github
       eventTypes: ["pull_request.labeled"]
     auth:
       mode: authorize
       allowedActors: ["alice"]
       allowAnyActor: false
       autoCorrelateMode: authorize
   ```
   `RouteConfig.validate()` and `RouteEngine` enforce fail-closed that `autoCorrelateMode: authorize` is rejected unless **all** of the following hold:
   - `spec.auth.mode == "authorize"`
   - `spec.auth.allowAnyActor == false`
   - `spec.auth.allowedActors` is non-empty
   - `spec.match.source` is explicitly set (non-empty)

---

## 3. Structured Projection & Backward Compatibility

`ThreadProjector.project_thread()` and `ThreadProjector.project_ticket()` automatically apply:
- **Structured Markdown & JSON rendering**: Events carrying semantic fields render title headings, status/priority badges, labels, safe links, correlation keys, summary, Markdown body, read-only attachment metadata, and any extra domain details.
- **Credential redaction & strict UTF-8 caps**: Every semantic field (including URLs and Markdown bodies) passes through `redact_string` and obeys `max_bytes` without splitting multi-byte UTF-8 codepoints.
- **100% Legacy fallback**: Events without standard semantic fields render identically to previous versions (`## <event_type> (<event_id>)` + redacted JSON payload block).

---

## 4. Offline Self-Check Tooling & JSON Schema

Plugin authors can validate Push or Pull output completely offline (zero `events.db` writes):

```bash
# Export the authoritative JSON Schema (Draft 2020-12)
zima events validate-contract --schema > event-envelope-semantic-v1.json

# Validate a JSON object, JSON array, or JSONL stream (including CLI Pull stdout!)
zima events validate-contract sample-events.jsonl

# Validate AND preview the final redacted Markdown projection offline
zima events validate-contract sample-events.jsonl --project

# Pipe directly from a cross-language Pull plugin for instant feedback
echo '{"protocol_version":1,"source":"ticket-feed","cursor":null,"config":{},"max_events":10}' \
  | python3 examples/polling-source/poll-tickets.py \
  | zima events validate-contract - --project
```

After ingesting live events into `events.db`, inspect aggregated Tickets via CLI or the read-only TUI:

```bash
zima ticket list
zima ticket show <ticket_id>
zima ticket show <ticket_id> --context
zima ui --tab tickets
```
