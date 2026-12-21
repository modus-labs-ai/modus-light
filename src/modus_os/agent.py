"""
Modus OS — Runnable End-to-End Agentic Loop
===========================================
Connects ReactiveDAGEngine, ToolKernel, TokenShield, Zanzibar ReBAC,
Step 5 FinOps (`reservation.max_tokens`), and ModusGatewayServer into a
working multi-step agent loop out of the box.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from modus_light import (
    AttenuationLevel,
    DAGNode,
    LifecyclePolicy,
    ModusLight,
)

from .gateway import create_gateway_server


def run_agentic_loop(
    goal: str,
    *,
    runtime: Optional[ModusLight] = None,
    upstream_url: str = "mock",
    upstream_api_key: Optional[str] = None,
    model: str = "modus-auto",
    max_tokens: int = 128,
    role: str = "admin",
    workdir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """
    Executes a full 3-stage agentic loop through the live OS gateway:
      1. Inspect workspace via capability-leased ToolKernel + context compression.
      2. Call `/v1/chat/completions` on ModusGatewayServer (enforcing TokenShield,
         Zanzibar ReBAC, and `max_tokens=reservation.max_tokens`).
      3. Persist verified result into Linda TupleSpace (and SQLite WAL if enabled).
    """
    rt = runtime or ModusLight(spend_cap_tokens=5000, workdir=workdir)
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
            title="Gateway Model Inference (Clamped max_tokens)",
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
            prompt = (
                f"Goal: {goal}\n"
                f"Sandbox: {recon['sandbox']}\n"
                f"Workspace entries:\n{recon['files']}\n"
                "Provide a concise engineering action plan."
            )
            req = urllib.request.Request(
                gateway_url,
                data=json.dumps(
                    {
                        "model": model,
                        "max_tokens": max_tokens,
                        "messages": [{"role": "user", "content": prompt}],
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Modus-Role": role,
                    "X-Modus-Sector": "inference",
                },
                method="POST",
            )
            with opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            answer = data["choices"][0]["message"]["content"]
            kernel_meta = data.get("modus_kernel") or {}
            return (
                True,
                {"answer": answer, "kernel": kernel_meta},
                None,
                0,  # Already billed atomically inside ModusGatewayServer
            )

        reasoned = deps["reason"]
        final_tuple = rt.submit_task(
            "agent_final_output",
            {"goal": goal, "plan": reasoned["answer"], "kernel": reasoned["kernel"]},
            priority=5,
        )
        return True, {"tuple_id": final_tuple.id, "plan": reasoned["answer"]}, None, 0

    try:
        report = rt.run_dag(nodes, _execute_node, max_concurrency=1)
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
