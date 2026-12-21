# Modus OS Gateway API Specification (v2.0)

This specification covers the HTTP control plane and OpenAI-compatible gateway served by `modus-light serve` and `python -m modus_os` (`src/modus_os/gateway.py`).

## Base URL & Content Types

- Default local bind: `http://127.0.0.1:8787`
- Request bodies: `application/json` (4 MiB hard cap)
- Responses: `application/json; charset=utf-8`, `text/event-stream; charset=utf-8` (when `stream: true`), `text/plain; version=0.0.4` (`/metrics`), or `text/html; charset=utf-8` (`/`).

---

## Authentication & Authorization Headers

When `MODUS_GATEWAY_API_KEY` (or `--api-key`) is configured, protected endpoints require one of:

- `Authorization: Bearer <gateway_api_key>`
- `X-Modus-API-Key: <gateway_api_key>`

Role identity is resolved in order:

1. `X-Modus-Identity`: HMAC-SHA256 signed token `role:expires_at:hmac_hex` issued with the runtime key (`sign_identity_token`). Fails `401` if tampered or expired.
2. `X-Modus-Role`: Caller role name (evaluated strictly through Zanzibar ReBAC). Refused with `403` when `--strict-auth` is enabled and omitted.
3. Optional single-use capability header `X-Modus-Lease`: JSON-serialized `CapabilityLease`. Redeemed once via `consume_lease()`.

---

## Endpoints

### `GET /`
Returns the single-page Control Plane dashboard HTML (uses DOM `textContent`, zero inline unsafe `innerHTML` sinks). Unauthenticated so operators can enter credentials in the UI form.

### `GET /health`
Returns runtime health status (`200 HEALTHY` or `503 DEGRADED`) with tenant FinOps metrics, tuple counts, OTP actor summary, and `air_gap_compliant`.

### `GET /metrics`
Returns Prometheus exposition metrics (`modus_finops_consumed_tokens`, `modus_finops_remaining_tokens`, `modus_finops_overdraft_tokens`, `modus_tuples_count`, `modus_actors_tripped`, `modus_gateway_requests_total`, `modus_gateway_errors_total`, `modus_gateway_streams_total`). Requires auth when `strict_auth` or `gateway_api_key` is active.

### `GET /api/telemetry` & `GET /v1/events`
Returns tenant-scoped live telemetry snapshot or up to 50 recent `kernel_events`. Requires auth when `strict_auth` or `gateway_api_key` is active.

### `GET /v1/models`
Lists logical model tiers (`modus-auto`, `flash_lite`, `flash`, `pro`).

### `POST /v1/chat/completions`
Drop-in OpenAI Chat Completions endpoint supporting both JSON (`stream: false`) and true SSE (`stream: true`):

- Masks PII/secrets/credentials across string `content`, multimodal content parts (`[{"type": "text", ...}]`), and `tool_calls[].function.arguments`.
- Blocks deterministic prompt-injection markers unless `X-Modus-Allow-Injection: true`.
- Clamps outbound `max_tokens` to `reservation.max_tokens` from Step 5 FinOps.
- Unshields restored entities on JSON replies and across chunk boundaries on SSE streams (unless `X-Modus-Unshield: false`).
- Settles exact `actual_tokens` in SQLite WAL on completion or releases/settles on abort/disconnect.

**Error codes:**
- `400 invalid_request`: malformed JSON, missing `messages`, non-positive `max_tokens`
- `401 authentication_error`: invalid/missing `Authorization` or `X-Modus-Identity`
- `402 spend_cap_exceeded` / `ceiling_breached`: Step 5 kill switch or post-settlement overrun
- `403 rebac_denied` / `prompt_injection_detected`: ReBAC policy denial, lease replay, or injection rule match
- `502 gateway_error` / upstream HTTP status on upstream failure

### `GET /v1/tasks` & `POST /v1/tasks`
Reads or enqueues tenant-scoped Linda `TaskTuple` items. `POST /v1/tasks` requires `L2_STANDARD_OPERATOR` on sector (`tasks` by default) and stamps `submitted_by` into the tuple payload.

### `GET /v1/approvals`, `POST /v1/approvals/{id}/approve`, `POST /v1/approvals/{id}/deny`
Lists and resolves dual-custody out-of-band approval requests (`PENDING` -> `APPROVED` / `DENIED`), enforcing separation of duties (requester cannot approve their own request).

---

## Minimal Programmatic Gateway Roundtrip

```python
import json
import threading
import urllib.request
from modus_light import ModusLight
from modus_os import create_gateway_server

rt = ModusLight(tenant_id="spec_demo", spend_cap_tokens=2000)
srv = create_gateway_server("127.0.0.1", 0, runtime=rt, upstream_url="mock", gateway_api_key="test-key")
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
        data=json.dumps({
            "model": "modus-auto",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "ping ops@example.com"}],
        }).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer test-key",
            "X-Modus-Role": "admin",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if "ops@example.com" not in data["choices"][0]["message"]["content"]:
            raise RuntimeError("expected unshielded response")
finally:
    srv.shutdown()
    srv.server_close()
```
