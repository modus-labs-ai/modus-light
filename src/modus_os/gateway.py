"""
Modus OS — OpenAI-Compatible Sovereign Agentic OS Gateway
=========================================================
Exposes `/v1/chat/completions` (sync & SSE streaming), `/v1/models`,
`/v1/tasks`, `/v1/approvals`, `/v1/events`, `/api/telemetry`, `/metrics`,
`/health`, and `/` (Control Plane UI) backed by ModusLight.
"""

from __future__ import annotations

import hmac
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple

from modus_light import ModusLight
from modus_light.exceptions import (
    AuthorizationDeniedError,
    ConfigurationError,
    ReservationCeilingBreachedError,
    SpendCapExceededError,
)
from modus_light.types import AttenuationLevel, CapabilityLease

from .dashboard import DASHBOARD_HTML
from .providers import (
    MAX_UPSTREAM_RESPONSE_BYTES,
    ModelRouter,
    dispatch_upstream_request,
    validate_upstream_url,
)


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _estimate_completion(resp_payload: Dict[str, Any]) -> int:
    total = 0
    for choice in resp_payload.get("choices") or []:
        msg = choice.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            total += _estimate_tokens(content)
        elif isinstance(content, list):
            total += _estimate_tokens(json.dumps(content))
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            total += _estimate_tokens(json.dumps(tool_calls))
    return max(1, total)


def sign_identity_token(secret_key: bytes, role: str, expires_at: float) -> str:
    """Produces `role:expires_at:hmac_hex` for tamper-proof `X-Modus-Identity` headers."""
    msg = f"{role}:{expires_at:.3f}".encode("utf-8")
    sig = hmac.new(secret_key, msg, hashlib.sha256).hexdigest()
    return f"{role}:{expires_at:.3f}:{sig}"


def verify_identity_token(secret_key: bytes, raw_header: str) -> Optional[str]:
    """Verifies signed `role:expires_at:hmac_hex` and returns the authenticated role."""
    parts = raw_header.strip().split(":")
    if len(parts) != 3:
        return None
    role, exp_str, sig = parts
    try:
        exp = float(exp_str)
    except ValueError:
        return None
    if time.time() >= exp or not role:
        return None
    expected = hmac.new(
        secret_key, f"{role}:{exp_str}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return role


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
        gateway_api_key: Optional[str] = None,
        cors_origins: Optional[List[str]] = None,
        block_injections: bool = True,
        allow_private_upstream: Optional[bool] = None,
        model_router: Optional[ModelRouter] = None,
        allow_unsigned_role: Optional[bool] = None,
    ):
        self.runtime = runtime
        self.upstream_url = validate_upstream_url(
            upstream_url, allow_private_upstream=allow_private_upstream
        )
        self.upstream_api_key = upstream_api_key
        self.default_role = default_role
        self.strict_auth = strict_auth
        self.allow_unsigned_role = (
            allow_unsigned_role if allow_unsigned_role is not None else (not strict_auth)
        )
        self.upstream_timeout = upstream_timeout
        self.gateway_api_key = (
            gateway_api_key
            if gateway_api_key is not None
            else (os.environ.get("MODUS_GATEWAY_API_KEY") or "").strip() or None
        )
        env_cors = (os.environ.get("MODUS_CORS_ORIGINS") or "").strip()
        self.cors_origins = (
            cors_origins
            if cors_origins is not None
            else ([o.strip() for o in env_cors.split(",") if o.strip()] if env_cors else [])
        )
        self.block_injections = block_injections
        self.model_router = model_router or ModelRouter()
        self._metrics_lock = threading.Lock()
        self._http_requests_total = 0
        self._http_errors_total = 0
        self._streams_completed_total = 0
        super().__init__(server_address, _GatewayHandler)

    def inc_metric(self, name: str, delta: int = 1) -> None:
        with self._metrics_lock:
            if name == "requests":
                self._http_requests_total += delta
            elif name == "errors":
                self._http_errors_total += delta
            elif name == "streams":
                self._streams_completed_total += delta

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
            for t in self.runtime.list_tasks(limit=20)
        ]
        health["upstream"] = self.upstream_url
        health["recent_tuples"] = recent_tuples
        if self.runtime.store is not None:
            health["recent_events"] = self.runtime.store.recent_events(
                limit=20, tenant_id=self.runtime.tenant_id
            )
        return health

    def prometheus_metrics(self) -> str:
        health = self.runtime.check_health()
        fin = health["finops"]
        actors = health["actors"]
        with self._metrics_lock:
            reqs = self._http_requests_total
            errs = self._http_errors_total
            streams = self._streams_completed_total
        lines = [
            "# HELP modus_finops_consumed_tokens Consumed tokens for active tenant",
            "# TYPE modus_finops_consumed_tokens gauge",
            f"modus_finops_consumed_tokens {fin['consumed_tokens']}",
            "# HELP modus_finops_remaining_tokens Remaining budget tokens",
            "# TYPE modus_finops_remaining_tokens gauge",
            f"modus_finops_remaining_tokens {fin['remaining_tokens']}",
            "# HELP modus_finops_overdraft_tokens Overdraft tokens beyond spend cap",
            "# TYPE modus_finops_overdraft_tokens gauge",
            f"modus_finops_overdraft_tokens {fin['overdraft_tokens']}",
            "# HELP modus_tuples_count Linda TupleSpace counts by status",
            "# TYPE modus_tuples_count gauge",
            f'modus_tuples_count{{status="PENDING"}} {health["pending_tuples"]}',
            f'modus_tuples_count{{status="LEASED"}} {health["leased_tuples"]}',
            f'modus_tuples_count{{status="COMPLETED"}} {health["completed_tuples"]}',
            f'modus_tuples_count{{status="FAILED"}} {health.get("failed_tuples", 0)}',
            "# HELP modus_actors_tripped Tripped OTP actors",
            "# TYPE modus_actors_tripped gauge",
            f"modus_actors_tripped {actors['actors_tripped']}",
            "# HELP modus_gateway_requests_total Gateway HTTP request count",
            "# TYPE modus_gateway_requests_total counter",
            f"modus_gateway_requests_total {reqs}",
            "# HELP modus_gateway_errors_total Gateway HTTP error count",
            "# TYPE modus_gateway_errors_total counter",
            f"modus_gateway_errors_total {errs}",
            "# HELP modus_gateway_streams_total Completed SSE streams",
            "# TYPE modus_gateway_streams_total counter",
            f"modus_gateway_streams_total {streams}",
        ]
        return "\n".join(lines) + "\n"


class _GatewayHandler(BaseHTTPRequestHandler):
    server: ModusGatewayServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _cors_origin_header(self) -> Optional[str]:
        origins = self.server.cors_origins
        if not origins:
            return None
        req_origin = self.headers.get("Origin")
        if "*" in origins:
            return "*"
        if req_origin and req_origin in origins:
            return req_origin
        return None

    def _write_cors_headers(self) -> None:
        allowed = self._cors_origin_header()
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            if allowed != "*":
                self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Modus-API-Key, X-Modus-Role, X-Modus-Sector, "
                "X-Modus-Lease, X-Modus-Identity, X-Modus-Unshield",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_bytes(self, status_code: int, content_type: str, body: bytes) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._write_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status_code: int, payload: Any) -> None:
        if status_code >= 400:
            self.server.inc_metric("errors")
        self._send_bytes(
            status_code,
            "application/json; charset=utf-8",
            json.dumps(payload).encode("utf-8"),
        )

    def _send_html(self, status_code: int, content: str) -> None:
        self._send_bytes(
            status_code, "text/html; charset=utf-8", content.encode("utf-8")
        )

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

    def _authenticate(
        self, *, require_when_strict: bool = True
    ) -> Tuple[Optional[str], Optional[Tuple[int, str, str]]]:
        """
        Authenticates incoming request via gateway API key (if configured) and
        cryptographically signed `X-Modus-Identity` (required when `strict_auth`
        and unsigned roles are disallowed). Returns `(role, None)` or `(None, err)`.
        """
        expected_key = self.server.gateway_api_key
        if expected_key:
            auth_hdr = self.headers.get("Authorization") or ""
            bearer = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
            alt_key = (self.headers.get("X-Modus-API-Key") or "").strip()
            supplied = bearer or alt_key
            if (
                not supplied
                or not secrets.compare_digest(supplied, expected_key)
            ):
                return None, (401, "authentication_error", "Valid Bearer or X-Modus-API-Key required")

        signed_ident = self.headers.get("X-Modus-Identity")
        if signed_ident:
            verified_role = self.server.runtime.rebac.verify_identity(signed_ident)
            if verified_role is None:
                return None, (401, "authentication_error", "Invalid or expired X-Modus-Identity token")
            return verified_role, None

        role = (self.headers.get("X-Modus-Role") or "").strip()
        if role:
            if not self.server.allow_unsigned_role:
                return None, (
                    401,
                    "authentication_error",
                    "Unsigned X-Modus-Role header is rejected in strict_auth mode; send X-Modus-Identity",
                )
            return role, None
        if self.server.strict_auth and require_when_strict:
            return None, (403, "rebac_denied", "Signed X-Modus-Identity header required")
        return self.server.default_role, None

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._write_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        self.server.inc_metric("requests")
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send_html(200, DASHBOARD_HTML)
            return
        if path == "/health":
            snap = self.server.runtime.check_health()
            snap["upstream"] = self.server.upstream_url
            code = 200 if snap["status"] == "HEALTHY" else 503
            self._send_json(code, snap)
            return
        if path == "/metrics":
            if self.server.strict_auth or self.server.gateway_api_key:
                _role, auth_err = self._authenticate()
                if auth_err is not None:
                    code, typ, msg = auth_err
                    self._send_json(code, {"error": {"message": msg, "type": typ}})
                    return
            self._send_bytes(
                200,
                "text/plain; version=0.0.4; charset=utf-8",
                self.server.prometheus_metrics().encode("utf-8"),
            )
            return

        if path in ("/api/telemetry", "/v1/tasks", "/v1/events", "/v1/approvals"):
            if self.server.strict_auth or self.server.gateway_api_key:
                _role, auth_err = self._authenticate()
                if auth_err is not None:
                    code, typ, msg = auth_err
                    self._send_json(code, {"error": {"message": msg, "type": typ}})
                    return

        if path == "/api/telemetry":
            self._send_json(200, self.server.telemetry_snapshot())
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
                    "tenant_id": t.tenant_id,
                    "topic": t.topic,
                    "status": t.status,
                    "priority": t.priority,
                    "lease_owner": t.lease_owner,
                    "payload": t.payload,
                }
                for t in self.server.runtime.list_tasks(limit=50)
            ]
            self._send_json(200, {"object": "list", "data": tuples})
            return

        if path == "/v1/events":
            events = (
                self.server.runtime.store.recent_events(
                    limit=50, tenant_id=self.server.runtime.tenant_id
                )
                if self.server.runtime.store is not None
                else []
            )
            self._send_json(200, {"object": "list", "data": events})
            return

        if path == "/v1/approvals":
            items = self.server.runtime.list_approvals(limit=50)
            self._send_json(200, {"object": "list", "data": items})
            return

        self._send_json(404, {"error": {"message": f"Unknown path {path}", "type": "not_found"}})

    def do_POST(self) -> None:
        self.server.inc_metric("requests")
        path = self.path.split("?", 1)[0]
        if path == "/v1/chat/completions":
            self._handle_chat_completions()
            return
        if path == "/v1/tasks":
            self._handle_submit_task()
            return
        if path.startswith("/v1/approvals/") and (
            path.endswith("/approve") or path.endswith("/deny")
        ):
            self._handle_approval_decision(path)
            return
        self._send_json(404, {"error": {"message": f"Unknown path {path}", "type": "not_found"}})

    def _handle_approval_decision(self, path: str) -> None:
        role, auth_err = self._authenticate()
        if auth_err is not None or role is None:
            code, typ, msg = auth_err or (403, "rebac_denied", "Forbidden")
            self._send_json(code, {"error": {"message": msg, "type": typ}})
            return

        try:
            self.server.runtime.rebac.authorize(
                subject=role,
                relation="can_execute",
                object_resource="approvals",
                required_level=AttenuationLevel.L2_STANDARD_OPERATOR,
            )
        except AuthorizationDeniedError as exc:
            self._send_json(403, {"error": {"message": str(exc), "type": "rebac_denied"}})
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) != 4:
            self._send_json(400, {"error": {"message": "Malformed approval path", "type": "invalid_request"}})
            return
        approval_id, action = parts[2], parts[3]
        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(400, {"error": {"message": err or "Bad request", "type": "invalid_request"}})
            return
        # Never accept caller-supplied reviewer impersonation: bind to authenticated identity.
        reviewer = role
        note = body.get("note")
        try:
            if action == "approve":
                updated = self.server.runtime.approve_request(
                    approval_id, reviewer=reviewer, note=str(note) if note else None
                )
            else:
                updated = self.server.runtime.deny_request(
                    approval_id, reviewer=reviewer, note=str(note) if note else None
                )
        except AuthorizationDeniedError as exc:
            self._send_json(403, {"error": {"message": str(exc), "type": "rebac_denied"}})
            return

        if updated is None:
            self._send_json(
                404,
                {
                    "error": {
                        "message": f"Approval {approval_id} not pending/found",
                        "type": "not_found",
                    }
                },
            )
            return
        self._send_json(200, updated)

    def _handle_submit_task(self) -> None:
        role, auth_err = self._authenticate()
        if auth_err is not None or role is None:
            code, typ, msg = auth_err or (403, "rebac_denied", "Forbidden")
            self._send_json(code, {"error": {"message": msg, "type": typ}})
            return

        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(400, {"error": {"message": err or "Bad request", "type": "invalid_request"}})
            return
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
        else:
            payload = dict(payload)
        payload["submitted_by"] = role
        raw_priority = body.get("priority")
        try:
            priority = int(raw_priority) if raw_priority is not None else 0
        except (TypeError, ValueError):
            self._send_json(400, {"error": {"message": "'priority' must be an integer", "type": "invalid_request"}})
            return
        task = self.server.runtime.submit_task(topic=topic, payload=payload, priority=priority)
        self._send_json(
            201,
            {"id": task.id, "topic": task.topic, "status": task.status, "priority": task.priority},
        )

    def _parse_optional_lease(self, role: str, sector: str) -> Tuple[Optional[CapabilityLease], Optional[str]]:
        raw_lease = self.headers.get("X-Modus-Lease")
        if not raw_lease:
            return None, None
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
                metadata=data.get("metadata") if isinstance(data.get("metadata"), dict) else {},
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None, "Malformed X-Modus-Lease header"

        if lease.subject.strip().lower() != role.strip().lower():
            return None, "Lease subject does not match authenticated role"
        if lease.relation.strip().lower() != "can_execute":
            return None, f"Lease relation '{lease.relation}' does not permit execution"
        if lease.object_resource.strip().lower() not in (sector.strip().lower(), "*"):
            return None, "Lease object_resource does not match X-Modus-Sector"
        rank = self.server.runtime.rebac.ATTENUATION_RANK[lease.attenuation_level]
        min_rank = self.server.runtime.rebac.ATTENUATION_RANK[AttenuationLevel.L2_STANDARD_OPERATOR]
        if rank < min_rank:
            return None, f"Lease attenuation level {lease.attenuation_level.value} is below L2"
        if not self.server.runtime.rebac.verify_lease(lease):
            return None, "Capability lease invalid or expired"
        return lease, None

    @staticmethod
    def _collect_literal_tokens(messages: List[Dict[str, Any]]) -> Set[str]:
        found: Set[str] = set()
        token_re = re.compile(r"<TOKEN_[A-Z0-9_]+>")

        def _scan(val: Any) -> None:
            if isinstance(val, str):
                found.update(token_re.findall(val))
            elif isinstance(val, list):
                for item in val:
                    _scan(item)
            elif isinstance(val, dict):
                for sub in val.values():
                    _scan(sub)

        _scan(messages)
        return found

    def _shield_string(
        self,
        text: str,
        combined_map: Dict[str, str],
        rt: ModusLight,
        reserved_literals: Set[str],
    ) -> Tuple[str, List[str]]:
        inj = rt.token_shield.detect_injection(text) if rt.token_shield else []
        blocked_set = set(reserved_literals) | set(combined_map.keys())
        masked, tmap = rt.shield_prompt(text, reserved_tokens=blocked_set)
        for tok, orig in tmap.items():
            combined_map[tok] = orig
        return masked, inj

    def _shield_message(
        self,
        msg: Dict[str, Any],
        combined_map: Dict[str, str],
        rt: ModusLight,
        reserved_literals: Set[str],
    ) -> Tuple[Dict[str, Any], int, List[str]]:
        copied = dict(msg)
        chars = 0
        injections: List[str] = []

        content = copied.get("content")
        if isinstance(content, str):
            masked, inj = self._shield_string(content, combined_map, rt, reserved_literals)
            copied["content"] = masked
            chars += len(masked)
            injections.extend(inj)
        elif isinstance(content, list):
            new_parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    p_copy = dict(part)
                    masked, inj = self._shield_string(p_copy["text"], combined_map, rt, reserved_literals)
                    p_copy["text"] = masked
                    chars += len(masked)
                    injections.extend(inj)
                    new_parts.append(p_copy)
                else:
                    new_parts.append(part)
            copied["content"] = new_parts

        tool_calls = copied.get("tool_calls")
        if isinstance(tool_calls, list):
            new_tcs = []
            for tc in tool_calls:
                if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                    tc_copy = dict(tc)
                    fn_copy = dict(tc_copy["function"])
                    args = fn_copy.get("arguments")
                    if isinstance(args, str):
                        masked, inj = self._shield_string(args, combined_map, rt, reserved_literals)
                        fn_copy["arguments"] = masked
                        chars += len(masked)
                        injections.extend(inj)
                    tc_copy["function"] = fn_copy
                    new_tcs.append(tc_copy)
                else:
                    new_tcs.append(tc)
            copied["tool_calls"] = new_tcs

        return copied, chars, injections

    def _unshield_response_payload(
        self, resp_payload: Dict[str, Any], combined_map: Dict[str, str], rt: ModusLight
    ) -> None:
        if not combined_map:
            return
        for choice in resp_payload.get("choices") or []:
            msg = choice.get("message")
            if not isinstance(msg, dict):
                continue
            if isinstance(msg.get("content"), str):
                msg["content"] = rt.unshield_text(msg["content"], combined_map)
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                        args = tc["function"].get("arguments")
                        if isinstance(args, str):
                            tc["function"]["arguments"] = rt.unshield_text(args, combined_map)

    def _handle_chat_completions(self) -> None:
        role, auth_err = self._authenticate()
        if auth_err is not None or role is None:
            code, typ, msg = auth_err or (403, "rebac_denied", "Forbidden")
            self._send_json(code, {"error": {"message": msg, "type": typ}})
            return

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

        sector = self.headers.get("X-Modus-Sector") or "inference"
        lease, lease_err = self._parse_optional_lease(role, sector)
        if lease_err is not None:
            self._send_json(403, {"error": {"message": lease_err, "type": "rebac_denied"}})
            return

        rt = self.server.runtime
        combined_map: Dict[str, str] = {}
        shielded_messages: List[Dict[str, Any]] = []
        prompt_chars = 0
        detected_injections: List[str] = []

        for msg in messages:
            if not isinstance(msg, dict):
                self._send_json(
                    400,
                    {"error": {"message": "Each message must be an object", "type": "invalid_request"}},
                )
                return

        reserved_literals = self._collect_literal_tokens(messages)
        for msg in messages:
            masked_msg, msg_chars, inj = self._shield_message(msg, combined_map, rt, reserved_literals)
            shielded_messages.append(masked_msg)
            prompt_chars += msg_chars
            detected_injections.extend(inj)

        if self.server.block_injections and detected_injections:
            self._record_event(
                rt.tenant_id,
                "prompt_injection_blocked",
                {"role": role, "rules": sorted(set(detected_injections))},
            )
            self._send_json(
                403,
                {
                    "error": {
                        "message": (
                            "Prompt injection blocked by TokenShield "
                            f"({', '.join(sorted(set(detected_injections)))})"
                        ),
                        "type": "prompt_injection_detected",
                    }
                },
            )
            return

        tools_schema = body.get("tools")
        if tools_schema:
            prompt_chars += len(json.dumps(tools_schema))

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

        if lease is not None and not rt.redeem_capability_lease(lease):
            rt.release_reservation(reservation)
            self._send_json(
                403,
                {
                    "error": {
                        "message": "Capability lease invalid, expired, or already redeemed",
                        "type": "rebac_denied",
                    }
                },
            )
            return

        wants_stream = bool(body.get("stream", False))
        requested_model = str(body.get("model", "modus-auto"))
        resolved_model = self.server.model_router.resolve_model(
            requested_model, self.server.upstream_url
        )

        corr_topic = f"gateway_inference:{uuid.uuid4().hex[:8]}"
        task = rt.submit_task(
            topic=corr_topic,
            payload={"role": role, "sector": sector, "model": resolved_model, "stream": wants_stream},
        )
        claimed = rt.claim_task("modus_gateway", topic=corr_topic)

        upstream_body = dict(body)
        upstream_body["model"] = resolved_model
        upstream_body["messages"] = shielded_messages
        upstream_body["max_tokens"] = reservation.max_tokens
        upstream_body["stream"] = wants_stream

        unshield_enabled = (self.headers.get("X-Modus-Unshield") or "true").lower() != "false"

        if wants_stream:
            self._handle_streaming_chat(
                rt=rt,
                reservation=reservation,
                task_id=task.id,
                claimed_id=claimed.id if claimed is not None else None,
                upstream_body=upstream_body,
                shielded_messages=shielded_messages,
                prompt_tokens=prompt_tokens,
                combined_map=combined_map,
                unshield_enabled=unshield_enabled,
            )
            return

        committed = False
        try:
            if self.server.upstream_url == "mock":
                resp_payload = self._run_mock_upstream(
                    upstream_body, shielded_messages, prompt_tokens, len(combined_map)
                )
            else:
                _kind, resp_payload = dispatch_upstream_request(
                    base_url=self.server.upstream_url,
                    body=upstream_body,
                    api_key=self.server.upstream_api_key or os.environ.get("MODUS_UPSTREAM_API_KEY"),
                    timeout=self.server.upstream_timeout,
                    stream=False,
                )

            usage = resp_payload.get("usage") or {}
            actual_tokens = int(
                usage.get("total_tokens")
                or (prompt_tokens + _estimate_completion(resp_payload))
            )
            rt.commit_spend(actual_tokens=actual_tokens, reservation=reservation)
            committed = True

            if unshield_enabled and combined_map:
                self._unshield_response_payload(resp_payload, combined_map, rt)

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
            if claimed is not None:
                rt.fail_task(claimed.id, {"error": str(exc)}, worker_id="modus_gateway")
            self._send_json(402, {"error": {"message": str(exc), "type": "ceiling_breached"}})
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(MAX_UPSTREAM_RESPONSE_BYTES).decode("utf-8", errors="replace")
            finally:
                exc.close()
            if claimed is not None:
                rt.fail_task(claimed.id, {"error": err_body}, worker_id="modus_gateway")
            self._send_json(exc.code, {"error": {"message": err_body, "type": "upstream_error"}})
        except Exception as exc:
            if claimed is not None:
                rt.fail_task(claimed.id, {"error": str(exc)}, worker_id="modus_gateway")
            self._send_json(502, {"error": {"message": str(exc), "type": "gateway_error"}})
        finally:
            if not committed:
                rt.release_reservation(reservation)

    def _handle_streaming_chat(
        self,
        *,
        rt: ModusLight,
        reservation: Any,
        task_id: int,
        claimed_id: Optional[int],
        upstream_body: Dict[str, Any],
        shielded_messages: List[Dict[str, Any]],
        prompt_tokens: int,
        combined_map: Dict[str, str],
        unshield_enabled: bool,
    ) -> None:
        """Streams OpenAI-compatible Server-Sent Events with bounded FinOps settlement."""
        streamed_chars = 0
        upstream_usage_tokens: Optional[int] = None
        committed = False
        headers_sent = False

        def _begin_sse_headers() -> None:
            nonlocal headers_sent
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self._write_cors_headers()
            self.end_headers()
            headers_sent = True

        def _emit_tail(pending: str) -> None:
            if not pending:
                return
            flushed_text = (
                rt.unshield_text(pending, combined_map)
                if unshield_enabled and combined_map
                else pending
            )
            tail_chunk = {
                "id": f"chatcmpl-tail-{task_id}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": upstream_body["model"],
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": flushed_text},
                        "finish_reason": None,
                    }
                ],
            }
            self.wfile.write(f"data: {json.dumps(tail_chunk)}\n\n".encode("utf-8"))

        try:
            if self.server.upstream_url == "mock":
                mock_full = self._run_mock_upstream(
                    upstream_body, shielded_messages, prompt_tokens, len(combined_map)
                )
                content = mock_full["choices"][0]["message"]["content"]
                if unshield_enabled and combined_map:
                    content = rt.unshield_text(content, combined_map)

                _begin_sse_headers()

                chunk_id = mock_full["id"]
                model_name = mock_full["model"]
                created = mock_full["created"]
                words = content.split(" ")
                for idx, word in enumerate(words):
                    piece = word if idx == 0 else f" {word}"
                    streamed_chars += len(piece)
                    event = {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_name,
                        "choices": [
                            {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                        ],
                    }
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                comp_toks = min(reservation.max_tokens, _estimate_tokens(content))
                total_toks = prompt_tokens + comp_toks
                upstream_usage_tokens = total_toks
                final_chunk = {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": comp_toks,
                        "total_tokens": total_toks,
                    },
                }
                self.wfile.write(f"data: {json.dumps(final_chunk)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            else:
                kind, upstream_res = dispatch_upstream_request(
                    base_url=self.server.upstream_url,
                    body=upstream_body,
                    api_key=self.server.upstream_api_key or os.environ.get("MODUS_UPSTREAM_API_KEY"),
                    timeout=self.server.upstream_timeout,
                    stream=True,
                )
                if kind == "json":
                    resp_payload = upstream_res
                    content = (resp_payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
                    if unshield_enabled and combined_map and isinstance(content, str):
                        content = rt.unshield_text(content, combined_map)
                    _begin_sse_headers()
                    chunk = {
                        "id": resp_payload.get("id", f"chatcmpl-{int(time.time())}"),
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": resp_payload.get("model", upstream_body["model"]),
                        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}],
                        "usage": resp_payload.get("usage"),
                    }
                    upstream_usage_tokens = (resp_payload.get("usage") or {}).get("total_tokens")
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    with upstream_res as up:
                        _begin_sse_headers()
                        pending_tail = ""
                        sent_done = False
                        while True:
                            raw_line = up.readline()
                            if not raw_line:
                                break
                            decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                            if not decoded.startswith("data:"):
                                self.wfile.write(raw_line)
                                self.wfile.flush()
                                continue
                            data_str = decoded[5:].strip()
                            if data_str == "[DONE]":
                                if pending_tail:
                                    _emit_tail(pending_tail)
                                    pending_tail = ""
                                self.wfile.write(b"data: [DONE]\n\n")
                                self.wfile.flush()
                                sent_done = True
                                break
                            try:
                                chunk_obj = json.loads(data_str)
                            except json.JSONDecodeError:
                                self.wfile.write((decoded + "\n\n").encode("utf-8"))
                                self.wfile.flush()
                                continue
                            if isinstance(chunk_obj.get("usage"), dict) and chunk_obj["usage"].get("total_tokens"):
                                upstream_usage_tokens = int(chunk_obj["usage"]["total_tokens"])
                            for ch in chunk_obj.get("choices") or []:
                                delta = ch.get("delta")
                                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                                    txt = pending_tail + delta["content"]
                                    streamed_chars += len(delta["content"])
                                    pending_tail = ""
                                    if unshield_enabled and combined_map:
                                        lt_idx = txt.rfind("<")
                                        if lt_idx != -1 and ">" not in txt[lt_idx:]:
                                            frag = txt[lt_idx:]
                                            if any(tok.startswith(frag) for tok in combined_map):
                                                txt, pending_tail = txt[:lt_idx], frag
                                        emit_part = rt.unshield_text(txt, combined_map)
                                    else:
                                        emit_part = txt
                                    delta["content"] = emit_part
                            self.wfile.write(f"data: {json.dumps(chunk_obj)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        if pending_tail:
                            _emit_tail(pending_tail)
                        if not sent_done:
                            self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()

            actual_tokens = int(
                upstream_usage_tokens
                or (prompt_tokens + max(1, (streamed_chars + 3) // 4))
            )
            rt.commit_spend(actual_tokens=actual_tokens, reservation=reservation)
            committed = True
            self.server.inc_metric("streams")
            if claimed_id is not None:
                rt.complete_task(
                    claimed_id,
                    {"actual_tokens": actual_tokens, "stream": True},
                    worker_id="modus_gateway",
                )
            self._record_event(
                rt.tenant_id,
                "gateway_stream_completion",
                {"actual_tokens": actual_tokens, "shielded": len(combined_map)},
            )
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(MAX_UPSTREAM_RESPONSE_BYTES).decode("utf-8", errors="replace")
            finally:
                exc.close()
            if claimed_id is not None:
                rt.fail_task(claimed_id, {"error": err_body}, worker_id="modus_gateway")
            if not headers_sent:
                self._send_json(exc.code, {"error": {"message": err_body, "type": "upstream_error"}})
            else:
                err_evt = json.dumps({"error": {"message": err_body, "type": "upstream_error"}})
                try:
                    self.wfile.write(f"data: {err_evt}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
        except (BrokenPipeError, ConnectionResetError):
            est_partial = prompt_tokens + max(0, (streamed_chars + 3) // 4)
            rt.commit_spend(actual_tokens=min(reservation.amount, est_partial), reservation=reservation)
            committed = True
            if claimed_id is not None:
                rt.fail_task(claimed_id, {"error": "client_disconnected"}, worker_id="modus_gateway")
        except ReservationCeilingBreachedError:
            committed = True
            if claimed_id is not None:
                rt.fail_task(claimed_id, {"error": "ceiling_breached"}, worker_id="modus_gateway")
        except Exception as exc:
            if claimed_id is not None:
                rt.fail_task(claimed_id, {"error": str(exc)}, worker_id="modus_gateway")
            if not headers_sent:
                self._send_json(502, {"error": {"message": str(exc), "type": "gateway_error"}})
            else:
                err_evt = json.dumps({"error": {"message": str(exc), "type": "gateway_error"}})
                try:
                    self.wfile.write(f"data: {err_evt}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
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


def create_gateway_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    runtime: Optional[ModusLight] = None,
    upstream_url: str = "mock",
    upstream_api_key: Optional[str] = None,
    default_role: str = "system",
    strict_auth: bool = False,
    gateway_api_key: Optional[str] = None,
    cors_origins: Optional[List[str]] = None,
    block_injections: bool = True,
    allow_private_upstream: Optional[bool] = None,
    model_router: Optional[ModelRouter] = None,
    allow_unsigned_role: Optional[bool] = None,
) -> ModusGatewayServer:
    """Creates a configured ModusGatewayServer instance."""
    rt = runtime or ModusLight()
    return ModusGatewayServer(
        (host, port),
        runtime=rt,
        upstream_url=upstream_url,
        upstream_api_key=upstream_api_key,
        default_role=default_role,
        strict_auth=strict_auth,
        gateway_api_key=gateway_api_key,
        cors_origins=cors_origins,
        block_injections=block_injections,
        allow_private_upstream=allow_private_upstream,
        model_router=model_router,
        allow_unsigned_role=allow_unsigned_role,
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
    gateway_api_key: Optional[str] = None,
    cors_origins: Optional[List[str]] = None,
    allow_unsigned_role: Optional[bool] = None,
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
        gateway_api_key=gateway_api_key,
        cors_origins=cors_origins,
        allow_unsigned_role=allow_unsigned_role,
    )
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback and srv.strict_auth and not srv.gateway_api_key:
        srv.server_close()
        raise ConfigurationError(
            "Refusing to bind non-loopback host with --strict-auth and no --api-key / MODUS_GATEWAY_API_KEY."
        )
    print(f"Modus OS Gateway listening on http://{host}:{srv.server_address[1]}")
    print(f"  Control Plane UI : http://{host}:{srv.server_address[1]}/")
    print(f"  OpenAI Endpoint  : http://{host}:{srv.server_address[1]}/v1/chat/completions")
    print(f"  Prometheus Metrics: http://{host}:{srv.server_address[1]}/metrics")
    print(f"  Upstream         : {srv.upstream_url}")
    if host not in ("127.0.0.1", "localhost", "::1") and not (srv.gateway_api_key or srv.strict_auth):
        print(
            "  WARNING: Binding non-loopback host without --api-key or --strict-auth!",
            flush=True,
        )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
