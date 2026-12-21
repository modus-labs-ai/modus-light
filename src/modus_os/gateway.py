"""
Modus OS — OpenAI-Compatible Sovereign Agentic OS Gateway
=========================================================
Exposes `/v1/chat/completions`, `/v1/models`, `/v1/tasks`, `/api/telemetry`,
`/health`, and `/` (Control Plane UI) backed by ModusLight.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from modus_light import ModusLight
from modus_light.exceptions import (
    AuthorizationDeniedError,
    ReservationCeilingBreachedError,
    SpendCapExceededError,
)
from modus_light.types import AttenuationLevel, CapabilityLease

from .dashboard import DASHBOARD_HTML


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


class ModusGatewayServer(ThreadingHTTPServer):
    """HTTP server carrying the shared ModusLight kernel and upstream config."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        runtime: ModusLight,
        upstream_url: str = "mock",
        upstream_api_key: Optional[str] = None,
        default_role: str = "system",
        strict_auth: bool = False,
        upstream_timeout: float = 60.0,
    ):
        self.runtime = runtime
        self.upstream_url = upstream_url.rstrip("/") if upstream_url != "mock" else "mock"
        self.upstream_api_key = upstream_api_key
        self.default_role = default_role
        self.strict_auth = strict_auth
        self.upstream_timeout = upstream_timeout
        super().__init__(server_address, _GatewayHandler)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        health = self.runtime.check_health()
        recent_tuples = [
            {
                "id": t.id,
                "topic": t.topic,
                "status": t.status,
                "priority": t.priority,
                "lease_owner": t.lease_owner,
            }
            for t in self.runtime.tuples.list_tuples(limit=20)
        ]
        health["upstream"] = self.upstream_url
        health["recent_tuples"] = recent_tuples
        if self.runtime.store is not None:
            health["recent_events"] = self.runtime.store.recent_events(limit=20)
        return health


class _GatewayHandler(BaseHTTPRequestHandler):
    server: ModusGatewayServer

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default noisy stderr HTTP access logs during programmatic/test runs.
        return

    def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status_code: int, content: str) -> None:
        body = content.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}, None
        try:
            length = int(raw_len)
        except ValueError:
            return None, "Invalid Content-Length header"
        if length < 0 or length > 4 * 1024 * 1024:
            return None, "Request body exceeds 4 MiB limit"
        raw = self.rfile.read(length)
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"Invalid JSON body: {exc}"
        if not isinstance(parsed, dict):
            return None, "JSON body must be an object"
        return parsed, None

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send_html(200, DASHBOARD_HTML)
            return
        if path == "/health" or path == "/api/telemetry":
            snap = self.server.telemetry_snapshot()
            code = 200 if snap["status"] == "HEALTHY" else 503 if path == "/health" else 200
            self._send_json(code, snap)
            return
        if path == "/v1/models":
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": "modus-auto", "object": "model", "owned_by": "modus-os"},
                        {"id": "flash_lite", "object": "model", "owned_by": "modus-os"},
                        {"id": "flash", "object": "model", "owned_by": "modus-os"},
                        {"id": "pro", "object": "model", "owned_by": "modus-os"},
                    ],
                },
            )
            return
        if path == "/v1/tasks":
            tuples = [
                {
                    "id": t.id,
                    "topic": t.topic,
                    "status": t.status,
                    "priority": t.priority,
                    "lease_owner": t.lease_owner,
                    "payload": t.payload,
                }
                for t in self.server.runtime.tuples.list_tuples(limit=50)
            ]
            self._send_json(200, {"object": "list", "data": tuples})
            return
        self._send_json(404, {"error": {"message": f"Unknown path {path}", "type": "not_found"}})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/chat/completions":
            self._handle_chat_completions()
            return
        if path == "/v1/tasks":
            self._handle_submit_task()
            return
        self._send_json(404, {"error": {"message": f"Unknown path {path}", "type": "not_found"}})

    def _handle_submit_task(self) -> None:
        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(400, {"error": {"message": err or "Bad request", "type": "invalid_request"}})
            return
        role = self.headers.get("X-Modus-Role") or (
            "" if self.server.strict_auth else self.server.default_role
        )
        sector = self.headers.get("X-Modus-Sector") or "tasks"
        try:
            self.server.runtime.rebac.authorize(
                subject=role,
                relation="can_execute",
                object_resource=sector,
                required_level=AttenuationLevel.L2_STANDARD_OPERATOR,
            )
        except AuthorizationDeniedError as exc:
            self._send_json(403, {"error": {"message": str(exc), "type": "rebac_denied"}})
            return

        topic = str(body.get("topic") or "default")
        payload = body.get("payload")
        if not isinstance(payload, dict):
            payload = {"data": payload}
        priority = int(body.get("priority") or 0)
        task = self.server.runtime.submit_task(topic=topic, payload=payload, priority=priority)
        self._send_json(
            201,
            {"id": task.id, "topic": task.topic, "status": task.status, "priority": task.priority},
        )

    def _verify_optional_lease(self, role: str, sector: str) -> Optional[str]:
        raw_lease = self.headers.get("X-Modus-Lease")
        if not raw_lease:
            return None
        try:
            data = json.loads(raw_lease)
            lease = CapabilityLease(
                lease_id=data["lease_id"],
                subject=data["subject"],
                relation=data["relation"],
                object_resource=data["object_resource"],
                attenuation_level=AttenuationLevel(data["attenuation_level"]),
                granted_at=float(data["granted_at"]),
                expires_at=float(data["expires_at"]),
                signature=data["signature"],
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return "Malformed X-Modus-Lease header"

        if lease.subject.strip().lower() != role.strip().lower():
            return "Lease subject does not match X-Modus-Role"
        if lease.object_resource.strip().lower() not in (sector.strip().lower(), "*"):
            return "Lease object_resource does not match X-Modus-Sector"
        if not self.server.runtime.redeem_capability_lease(lease):
            return "Capability lease invalid, expired, or already redeemed"
        return None

    def _handle_chat_completions(self) -> None:
        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(400, {"error": {"message": err or "Bad request", "type": "invalid_request"}})
            return

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_json(
                400,
                {"error": {"message": "'messages' must be a non-empty list", "type": "invalid_request"}},
            )
            return

        role = self.headers.get("X-Modus-Role") or (
            "" if self.server.strict_auth else self.server.default_role
        )
        if not role:
            self._send_json(
                403,
                {"error": {"message": "X-Modus-Role header is required", "type": "rebac_denied"}},
            )
            return
        sector = self.headers.get("X-Modus-Sector") or "inference"

        lease_err = self._verify_optional_lease(role, sector)
        if lease_err is not None:
            self._send_json(403, {"error": {"message": lease_err, "type": "rebac_denied"}})
            return

        # 1. TokenShield inbound sanitization (0 wire tokens)
        rt = self.server.runtime
        combined_map: Dict[str, str] = {}
        shielded_messages: List[Dict[str, Any]] = []
        prompt_chars = 0
        for msg in messages:
            if not isinstance(msg, dict):
                self._send_json(
                    400,
                    {"error": {"message": "Each message must be an object", "type": "invalid_request"}},
                )
                return
            copied = dict(msg)
            content = copied.get("content")
            if isinstance(content, str):
                masked, tmap = rt.shield_prompt(content)
                # Ensure unique token keys across multiple messages.
                for tok, orig in tmap.items():
                    if tok in combined_map and combined_map[tok] != orig:
                        new_tok = f"{tok[:-1]}_{len(combined_map)}>"
                        masked = masked.replace(tok, new_tok)
                        combined_map[new_tok] = orig
                    else:
                        combined_map[tok] = orig
                copied["content"] = masked
                prompt_chars += len(masked)
            shielded_messages.append(copied)

        prompt_tokens = max(1, (prompt_chars + 3) // 4)
        requested_max = body.get("max_tokens")
        if requested_max is None:
            requested_max = 256
        try:
            gen_budget = int(requested_max)
        except (TypeError, ValueError):
            self._send_json(
                400,
                {"error": {"message": "'max_tokens' must be an integer", "type": "invalid_request"}},
            )
            return
        if gen_budget <= 0:
            self._send_json(
                400,
                {"error": {"message": "'max_tokens' must be positive", "type": "invalid_request"}},
            )
            return

        estimated_total = prompt_tokens + gen_budget

        # 2. Zanzibar ReBAC + Step 5 FinOps Pre-Dispatch Kill Switch
        try:
            reservation = rt.authorize_step(
                role=role,
                sector=sector,
                estimated_tokens=estimated_total,
                prompt_tokens=prompt_tokens,
            )
        except AuthorizationDeniedError as exc:
            self._record_event(rt.tenant_id, "rebac_denied", {"role": role, "sector": sector})
            self._send_json(403, {"error": {"message": str(exc), "type": "rebac_denied"}})
            return
        except SpendCapExceededError as exc:
            self._record_event(
                rt.tenant_id,
                "finops_kill_switch",
                {"role": role, "requested": estimated_total},
            )
            self._send_json(402, {"error": {"message": str(exc), "type": "spend_cap_exceeded"}})
            return

        # 3. Record coordination tuple and dispatch upstream with clamped max_tokens
        task = rt.submit_task(
            topic="gateway_inference",
            payload={"role": role, "sector": sector, "model": body.get("model", "modus-auto")},
        )
        claimed = rt.claim_task("modus_gateway", topic="gateway_inference")
        committed = False
        try:
            upstream_body = dict(body)
            upstream_body["messages"] = shielded_messages
            upstream_body["max_tokens"] = reservation.max_tokens
            upstream_body["stream"] = False

            if self.server.upstream_url == "mock":
                resp_payload = self._run_mock_upstream(
                    upstream_body, shielded_messages, prompt_tokens, len(combined_map)
                )
            else:
                resp_payload = self._forward_upstream(upstream_body)

            usage = resp_payload.get("usage") or {}
            actual_tokens = int(
                usage.get("total_tokens")
                or (prompt_tokens + _estimate_completion(resp_payload))
            )
            rt.commit_spend(actual_tokens=actual_tokens, reservation=reservation)
            committed = True

            unshield_header = (self.headers.get("X-Modus-Unshield") or "true").lower()
            if unshield_header != "false" and combined_map:
                for choice in resp_payload.get("choices") or []:
                    msg = choice.get("message")
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        msg["content"] = rt.unshield_text(msg["content"], combined_map)

            if claimed is not None:
                rt.complete_task(
                    claimed.id,
                    {"actual_tokens": actual_tokens, "masked_entities": len(combined_map)},
                    worker_id="modus_gateway",
                )

            resp_payload["modus_kernel"] = {
                "shielded_entities": len(combined_map),
                "reserved_max_tokens": reservation.max_tokens,
                "actual_tokens_billed": actual_tokens,
                "remaining_budget_tokens": rt.finops.remaining_budget,
                "tuple_id": task.id,
            }
            self._record_event(
                rt.tenant_id,
                "gateway_completion",
                {"actual_tokens": actual_tokens, "shielded": len(combined_map)},
            )
            self._send_json(200, resp_payload)
        except ReservationCeilingBreachedError as exc:
            committed = True
            self._send_json(402, {"error": {"message": str(exc), "type": "ceiling_breached"}})
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            self._send_json(exc.code, {"error": {"message": err_body, "type": "upstream_error"}})
        except Exception as exc:
            self._send_json(502, {"error": {"message": str(exc), "type": "gateway_error"}})
        finally:
            if not committed:
                rt.release_reservation(reservation)

    def _record_event(self, tenant_id: str, event_type: str, detail: Dict[str, Any]) -> None:
        if self.server.runtime.store is not None:
            self.server.runtime.store.record_event(tenant_id, event_type, detail)

    def _run_mock_upstream(
        self,
        upstream_body: Dict[str, Any],
        shielded_messages: List[Dict[str, Any]],
        prompt_tokens: int,
        shielded_count: int,
    ) -> Dict[str, Any]:
        last_user = ""
        for msg in reversed(shielded_messages):
            if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                last_user = msg["content"]
                break
        max_out = int(upstream_body.get("max_tokens", 128))
        reply = (
            f"[Modus OS Sovereign Mock] Processed shielded request ({shielded_count} entities masked, "
            f"max_tokens ceiling={max_out}): {last_user[:160]}"
        )
        completion_tokens = min(max_out, _estimate_tokens(reply))
        return {
            "id": f"chatcmpl-modus-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": upstream_body.get("model", "modus-auto"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    def _forward_upstream(self, upstream_body: Dict[str, Any]) -> Dict[str, Any]:
        base = self.server.upstream_url
        endpoint = base if base.endswith("/chat/completions") else f"{base}/v1/chat/completions"
        if base.endswith("/v1"):
            endpoint = f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        api_key = self.server.upstream_api_key or os.environ.get("MODUS_UPSTREAM_API_KEY")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(upstream_body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        # Bypass HTTP_PROXY for loopback upstreams (local Ollama, LiteLLM, vLLM).
        is_local = any(
            h in endpoint for h in ("//127.0.0.1", "//localhost", "//[::1]")
        )
        if is_local:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ctx = opener.open(req, timeout=self.server.upstream_timeout)
        else:
            ctx = urllib.request.urlopen(req, timeout=self.server.upstream_timeout)
        with ctx as resp:
            return json.loads(resp.read().decode("utf-8"))


def _estimate_completion(resp_payload: Dict[str, Any]) -> int:
    total = 0
    for choice in resp_payload.get("choices") or []:
        msg = choice.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            total += _estimate_tokens(content)
    return max(1, total)


def create_gateway_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    runtime: Optional[ModusLight] = None,
    upstream_url: str = "mock",
    upstream_api_key: Optional[str] = None,
    default_role: str = "system",
    strict_auth: bool = False,
) -> ModusGatewayServer:
    """Creates a configured ModusGatewayServer instance (useful for tests & embedding)."""
    rt = runtime or ModusLight()
    return ModusGatewayServer(
        (host, port),
        runtime=rt,
        upstream_url=upstream_url,
        upstream_api_key=upstream_api_key,
        default_role=default_role,
        strict_auth=strict_auth,
    )


def serve_gateway(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    runtime: Optional[ModusLight] = None,
    upstream_url: str = "mock",
    upstream_api_key: Optional[str] = None,
    default_role: str = "system",
    strict_auth: bool = False,
) -> None:
    """Starts the blocking Agentic OS HTTP gateway and dashboard."""
    srv = create_gateway_server(
        host=host,
        port=port,
        runtime=runtime,
        upstream_url=upstream_url,
        upstream_api_key=upstream_api_key,
        default_role=default_role,
        strict_auth=strict_auth,
    )
    print(f"Modus OS Gateway listening on http://{host}:{srv.server_address[1]}")
    print(f"  Control Plane UI : http://{host}:{srv.server_address[1]}/")
    print(f"  OpenAI Endpoint  : http://{host}:{srv.server_address[1]}/v1/chat/completions")
    print(f"  Upstream         : {srv.upstream_url}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
