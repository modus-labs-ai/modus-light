"""
Modus OS — Multi-Turn Tool-Calling Agentic Runtime Loop
=======================================================
Connects ReactiveDAGEngine (with optional durable workflow checkpointing),
ToolKernel (CapabilityLease + PolicyGuardian + Bubblewrap), TokenShield,
Zanzibar ReBAC, Step 5 FinOps (`reservation.max_tokens`), and ModusGatewayServer
into a bounded multi-turn ReAct / tool-calling loop out of the box.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from modus_light import (
    AttenuationLevel,
    DAGNode,
    LifecyclePolicy,
    ModusLight,
)
from modus_light.exceptions import AuthorizationDeniedError, DualCustodyRequiredError

from .gateway import create_gateway_server

AGENT_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Execute a read/build command inside the sandboxed workspace.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file inside the workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a verified file inside the workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
]


def _dispatch_agent_tool(
    rt: ModusLight, role: str, name: str, raw_args: str
) -> Tuple[bool, str, Optional[str]]:
    """Executes one model-requested tool call under ToolKernel + approval gates."""
    try:
        args = json.loads(raw_args) if raw_args else {}
    except json.JSONDecodeError as exc:
        return False, json.dumps({"error": f"Invalid tool JSON: {exc}"}), None

    try:
        if name == "run_shell":
            cmd = str(args.get("command") or "")
            res = rt.run_tool_shell(cmd, role=role, sector="shell")
            out = rt.compress_logs(res.output or (res.error or ""), max_lines=40)
            return True, json.dumps({"allowed": res.allowed, "output": out, "exit_code": res.exit_code}), None

        if name == "read_file":
            res = rt.tools.read_file(Path(str(args.get("path") or "")), subject=role)
            return True, json.dumps({"allowed": res.allowed, "content": res.output[:4000]}), None

        if name == "write_file":
            res = rt.tools.write_file(
                Path(str(args.get("path") or "")),
                str(args.get("content") or ""),
                subject=role,
            )
            return True, json.dumps({"allowed": res.allowed, "output": res.output, "error": res.error}), None

        return False, json.dumps({"error": f"Unknown tool '{name}'"}), None
    except DualCustodyRequiredError as exc:
        approval = rt.request_approval(
            subject=role,
            action=name,
            sector="shell",
            resource=str(args.get("command") or args.get("path") or name),
            payload=args if isinstance(args, dict) else {"raw": raw_args},
            reason=str(exc),
        )
        return False, json.dumps({"pending_approval": approval["approval_id"]}), approval["approval_id"]
    except AuthorizationDeniedError as exc:
        return False, json.dumps({"error": str(exc)}), None


def run_agentic_loop(
    goal: str,
    *,
    runtime: Optional[ModusLight] = None,
    upstream_url: str = "mock",
    upstream_api_key: Optional[str] = None,
    model: str = "modus-auto",
    max_tokens: int = 128,
    max_turns: int = 5,
    role: str = "admin",
    workdir: Optional[str | Path] = None,
    workflow_id: Optional[str] = None,
    include_tools: bool = False,
    auto_grant_role: bool = False,
) -> Dict[str, Any]:
    """
    Executes a bounded multi-turn agentic loop through ModusGatewayServer:
      1. Inspect workspace via single-use capability-leased ToolKernel + compression.
      2. Run bounded multi-turn LLM + ToolKernel ReAct loop over `/v1/chat/completions`.
      3. Persist verified result into Linda TupleSpace (and SQLite WAL if enabled).
    """
    rt = runtime or ModusLight(spend_cap_tokens=5000, workdir=workdir)
    if auto_grant_role:
        rt.rebac.add_relation(
            role, "can_execute", "shell", max_level=AttenuationLevel.L3_PRIVILEGED_AGENT
        )
        rt.rebac.add_relation(
            role, "can_execute", "inference", max_level=AttenuationLevel.L3_PRIVILEGED_AGENT
        )

    srv = create_gateway_server(
        "127.0.0.1",
        0,
        runtime=rt,
        upstream_url=upstream_url,
        upstream_api_key=upstream_api_key,
        default_role=role,
        strict_auth=True,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    gateway_url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"

    nodes = [
        DAGNode(
            node_id="inspect",
            title="Leased ToolKernel Workspace Recon",
            topic="agent_recon",
            role=role,
            sector="shell",
            estimated_tokens=30,
        ),
        DAGNode(
            node_id="reason",
            title="Gateway Multi-Turn Bounded Inference",
            topic="agent_reason",
            role=role,
            sector="inference",
            depends_on=["inspect"],
            estimated_tokens=max_tokens + 64,
        ),
        DAGNode(
            node_id="commit",
            title="Verified Artifact Persistence",
            topic="agent_commit",
            role=role,
            sector="inference",
            depends_on=["reason"],
            lifecycle_policy=LifecyclePolicy.EMPIRICAL_VERIFICATION_BOUNDED,
            estimated_tokens=20,
        ),
    ]

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _execute_node(
        node: DAGNode, deps: Dict[str, Any]
    ) -> Tuple[bool, Any, Optional[str], int]:
        if node.node_id == "inspect":
            lease = rt.issue_capability_lease(
                role,
                "can_execute",
                "shell",
                level=AttenuationLevel.L2_STANDARD_OPERATOR,
            )
            res = rt.run_tool_shell(
                "ls -1 | head -n 15",
                role=role,
                sector="shell",
                lease=lease,
            )
            if not res.allowed:
                return False, None, res.error or "ToolKernel failed", 0
            summary = rt.compress_logs(res.output, max_lines=15)
            return True, {"files": summary, "sandbox": res.sandbox_mode}, None, 0

        if node.node_id == "reason":
            recon = deps["inspect"]
            messages: List[Dict[str, Any]] = [
                {
                    "role": "user",
                    "content": (
                        f"Goal: {goal}\n"
                        f"Sandbox: {recon['sandbox']}\n"
                        f"Workspace entries:\n{recon['files']}\n"
                        "Provide a concise engineering action plan."
                    ),
                }
            ]
            turns_executed = 0
            tool_history: List[Dict[str, Any]] = []
            final_answer = ""
            final_kernel: Dict[str, Any] = {}

            for _turn in range(max(1, max_turns)):
                turns_executed += 1
                req_body: Dict[str, Any] = {
                    "model": model,
                    "max_tokens": max_tokens,
                    "messages": messages,
                }
                if include_tools:
                    req_body["tools"] = AGENT_TOOL_SCHEMAS

                ident_tok = rt.rebac.sign_identity(role, expires_at=time.time() + 120.0)
                headers = {
                    "Content-Type": "application/json",
                    "X-Modus-Role": role,
                    "X-Modus-Identity": ident_tok,
                    "X-Modus-Sector": "inference",
                }
                if srv.gateway_api_key:
                    headers["Authorization"] = f"Bearer {srv.gateway_api_key}"

                req = urllib.request.Request(
                    gateway_url,
                    data=json.dumps(req_body).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with opener.open(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))

                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                final_kernel = data.get("modus_kernel") or {}
                tool_calls = msg.get("tool_calls") or []

                if not tool_calls:
                    final_answer = str(msg.get("content") or "")
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": tool_calls,
                    }
                )
                for tc in tool_calls:
                    tc_id = tc.get("id", "call_0")
                    fn = tc.get("function") or {}
                    t_name = str(fn.get("name") or "")
                    t_args = str(fn.get("arguments") or "{}")
                    ok, tool_out, approval_id = _dispatch_agent_tool(rt, role, t_name, t_args)
                    tool_history.append({"tool": t_name, "ok": ok, "approval_id": approval_id})
                    if approval_id is not None:
                        return (
                            False,
                            None,
                            f"Pending dual-custody approval: {approval_id}",
                            0,
                        )
                    messages.append(
                        {"role": "tool", "tool_call_id": tc_id, "content": tool_out}
                    )

            return (
                True,
                {
                    "answer": final_answer,
                    "kernel": final_kernel,
                    "turns": turns_executed,
                    "tool_calls": tool_history,
                },
                None,
                0,
            )

        reasoned = deps["reason"]
        final_tuple = rt.submit_task(
            "agent_final_output",
            {
                "goal": goal,
                "plan": reasoned["answer"],
                "kernel": reasoned["kernel"],
                "turns": reasoned.get("turns", 1),
            },
            priority=5,
        )
        return True, {"tuple_id": final_tuple.id, "plan": reasoned["answer"]}, None, 0

    try:
        report = rt.run_dag(nodes, _execute_node, max_concurrency=1, workflow_id=workflow_id)
        finops = rt.finops.get_finops_summary()
        return {
            "status": report.status,
            "run_id": report.run_id,
            "duration_seconds": report.duration_seconds,
            "results": report.results,
            "finops": finops,
            "persistence": "SQLITE_WAL" if rt.store is not None else "IN_MEMORY",
        }
    finally:
        srv.shutdown()
        srv.server_close()
