# Generic Signed JSON Webhook Example (`generic-webhook`)

This example demonstrates onboarding a non-GitHub event channel (`generic-webhook`) end-to-end using only YAML configs and the built-in `generic-webhook` `EventSource` plugin — with zero changes to Zima's queue, ledger, or executor core.

## Config Files

Copy these files into your `ZIMA_HOME/configs/` directories (default `~/.zima/configs/`):

- `agent.yaml` → `~/.zima/configs/agents/ops-triage-agent.yaml`
- `workflow.yaml` → `~/.zima/configs/workflows/ops-triage-workflow.yaml`
- `pjob.yaml` → `~/.zima/configs/pjobs/ops-triage-pjob.yaml`
- `route.yaml` → `~/.zima/configs/routes/ops-alerts-route.yaml`

## Run the Gateway

```bash
export ZIMA_WEBHOOK_SECRET="replace-with-your-secret"
zima serve --foreground --route ops-alerts-route --max-concurrency 2 --port 8765
```

## Send a Signed Event

Send events to `POST /webhook/generic-webhook` with `X-Zima-Timestamp` (Unix seconds) and `X-Zima-Signature` (`sha256=<HMAC-SHA256(secret, "<timestamp>.<raw_body>")>`):

```bash
BODY='{"channel":"ops-alerts","thread_id":"inc-42","event_type":"message.created","delivery_id":"dlv-001","sender":{"id":"alice"},"message":{"text":"High latency on api-1"}}'
TS=$(date +%s)
SIG="sha256=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$ZIMA_WEBHOOK_SECRET" -r | awk '{print $1}')"

curl -X POST http://127.0.0.1:8765/webhook/generic-webhook \
  -H "Content-Type: application/json" \
  -H "X-Zima-Timestamp: $TS" \
  -H "X-Zima-Signature: $SIG" \
  -d "$BODY"
```

## Inspect & Dry-Run

```bash
zima events list --source generic-webhook
zima events thread webhook:topic:ops-alerts:inc-42 --format md
zima route test <event_id>
```
