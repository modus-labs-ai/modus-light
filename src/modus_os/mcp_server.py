"""
Modus OS — JSON-RPC 2.0 MCP Server & Tool Firewall
==================================================
Provides a zero-dependency Model Context Protocol (MCP) server over stdio
(`modus-light mcp-serve`) or HTTP (`--http-port`) so external agents and IDE
hosts route every shell/file/task call through Zanzibar ReBAC, PolicyGuardian,
Bubblewrap sandbox, TokenShield, and the dual-custody approval queue.
"""

from __future__ import annotations

import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from modus_light import AttenuationLevel, ModusLight, __version__ as _MODUS_VERSION
from modus_light.exceptions import AuthorizationDeniedError, DualCustodyRequiredError


class ModusMCPServer:
    """Capability-gated MCP JSON-RPC 2.0 tool server backed by ModusLight."""

    PROTOCOL_VERSION = "2024-11-05"

    def __init__(self, runtime: ModusLight, *, default_role: str = "operator"):
        self.runtime = runtime
        self.default_role = default_role

    def list_tools(self) -> Dict[str, Any]:
        return {
            "tools": [
                {
                    "name": "modus_shield_text",
                    "description": "Sanitizes text with TokenShield (0 wire tokens) and detects injections.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                },
                {
                    "name": "modus_run_shell",
                    "description": "Executes a sandboxed command via ReBAC, PolicyGuardian, and bwrap.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "role": {"type": "string"},
                            "allow_guarded": {"type": "boolean"},
                        },
                        "required": ["command"],
                    },
                },
                {
                    "name": "modus_read_file",
                    "description": "Reads a workspace-jailed file with ReBAC L1 authorization.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "role": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                },
                {
                    "name": "modus_write_file",
                    "description": "Writes a workspace-jailed file with AST verification.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "role": {"type": "string"},
                            "reject_placeholders": {"type": "boolean"},
                        },
                        "required": ["path", "content"],
                    },
                },
                {
                    "name": "modus_submit_task",
                    "description": "Submits a tuple task into Linda TupleSpace.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "topic": {"type": "string"},
                            "payload": {"type": "object"},
                            "priority": {"type": "integer"},
                            "role": {"type": "string"},
                        },
                        "required": ["topic", "payload"],
                    },
                },
                {
                    "name": "modus_runtime_health",
                    "description": "Returns Modus Light health, FinOps budget, and tuple telemetry.",
                    "inputSchema": {"type": "object", "properties": {}},
                },
            ]
        }

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        role = str(arguments.get("role") or self.default_role)
        try:
            if name == "modus_shield_text":
                raw = str(arguments.get("text") or "")
                masked, tmap = self.runtime.shield_prompt(raw)
                injections = (
                    self.runtime.token_shield.detect_injection(raw)
                    if self.runtime.token_shield
                    else []
                )
                return self._tool_ok(
                    {
                        "masked": masked,
                        "entities_masked": len(tmap),
                        "injection_flags": injections,
                    }
                )

            if name == "modus_run_shell":
                cmd = str(arguments.get("command") or "")
                allow_guarded = bool(arguments.get("allow_guarded", False))
                try:
                    res = self.runtime.run_tool_shell(
                        cmd, role=role, sector="shell", allow_guarded=allow_guarded
                    )
                    return self._tool_ok(
                        {
                            "allowed": res.allowed,
                            "exit_code": res.exit_code,
                            "sandbox_mode": res.sandbox_mode,
                            "output": res.output,
                            "error": res.error,
                        }
                    )
                except DualCustodyRequiredError as exc:
                    approval = self.runtime.request_approval(
                        subject=role,
                        action="shell",
                        sector="shell",
                        resource=cmd,
                        payload={"command": cmd},
                        reason=str(exc),
                    )
                    return self._tool_error(
                        {
                            "status": "PENDING_APPROVAL",
                            "approval_id": approval["approval_id"],
                            "reason": str(exc),
                        }
                    )

            if name == "modus_read_file":
                target = Path(str(arguments.get("path") or ""))
                res = self.runtime.tools.read_file(target, subject=role, sector="filesystem")
                return self._tool_ok({"allowed": res.allowed, "output": res.output})

            if name == "modus_write_file":
                target = Path(str(arguments.get("path") or ""))
                content = str(arguments.get("content") or "")
                res = self.runtime.tools.write_file(
                    target,
                    content,
                    subject=role,
                    sector="filesystem",
                    verify_python_ast=str(target).endswith(".py"),
                    reject_placeholders=bool(arguments.get("reject_placeholders", False)),
                )
                return self._tool_ok(
                    {"allowed": res.allowed, "output": res.output, "error": res.error}
                )

            if name == "modus_submit_task":
                self.runtime.rebac.authorize(
                    role,
                    "can_execute",
                    "tasks",
                    required_level=AttenuationLevel.L2_STANDARD_OPERATOR,
                )
                topic = str(arguments.get("topic") or "default")
                payload = arguments.get("payload")
                if not isinstance(payload, dict):
                    payload = {"data": payload}
                payload = dict(payload)
                payload["submitted_by"] = role
                task = self.runtime.submit_task(
                    topic=topic,
                    payload=payload,
                    priority=int(arguments.get("priority") or 0),
                )
                return self._tool_ok({"tuple_id": task.id, "status": task.status})

            if name == "modus_runtime_health":
                return self._tool_ok(self.runtime.check_health())

            return self._tool_error({"error": f"Unknown tool '{name}'"})
        except AuthorizationDeniedError as exc:
            return self._tool_error({"error": str(exc), "type": "rebac_denied"})

    @staticmethod
    def _tool_ok(payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "isError": False,
        }

    @staticmethod
    def _tool_error(payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "isError": True,
        }

    def handle_rpc(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Processes a single JSON-RPC 2.0 request object and returns response or None."""
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "notifications/initialized" or req_id is None and str(method).startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "modus-light-mcp", "version": _MODUS_VERSION},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": self.list_tools()}
        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid tool arguments"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": self.call_tool(tool_name, args),
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_mcp_stdio(runtime: ModusLight, *, role: str = "operator") -> int:
    """Runs line-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    server = ModusMCPServer(runtime, default_role=role)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue
        resp = server.handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


def create_mcp_http_server(
    runtime: ModusLight,
    *,
    host: str = "127.0.0.1",
    port: int = 8788,
    role: str = "operator",
    api_key: Optional[str] = None,
) -> ThreadingHTTPServer:
    mcp = ModusMCPServer(runtime, default_role=role)

    class _MCPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if api_key:
                auth = self.headers.get("Authorization") or ""
                token = (
                    auth[7:].strip()
                    if auth.startswith("Bearer ")
                    else (self.headers.get("X-Modus-API-Key") or "")
                )
                if not secrets.compare_digest(token, api_key):
                    self._reply_json(401, {"error": "Unauthorized"})
                    return

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._reply_json(400, {"error": "Invalid Content-Length header"})
                return
            if length < 0 or length > 4 * 1024 * 1024:
                self._reply_json(413, {"error": "Request body exceeds 4 MiB limit"})
                return

            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._reply_json(400, {"error": f"Invalid JSON-RPC payload: {exc}"})
                return
            if not isinstance(body, dict):
                self._reply_json(400, {"error": "JSON-RPC payload must be an object"})
                return

            resp = mcp.handle_rpc(body) or {}
            self._reply_json(200, resp)

        def _reply_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return ThreadingHTTPServer((host, port), _MCPHandler)


def serve_mcp_http(
    runtime: ModusLight,
    *,
    host: str = "127.0.0.1",
    port: int = 8788,
    role: str = "operator",
    api_key: Optional[str] = None,
) -> None:
    srv = create_mcp_http_server(runtime, host=host, port=port, role=role, api_key=api_key)
    print(f"Modus MCP HTTP server listening on http://{host}:{srv.server_address[1]}/mcp")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
