#!/usr/bin/env python3
"""
Integration Recipe: MCP Tool-Call Firewall (Zanzibar + PolicyGuardian)
======================================================================
Demonstrates wrapping JSON-RPC `tools/call` payloads (Model Context Protocol
style) with Modus Light's ToolKernel:
  - Single-use HMAC CapabilityLease required per privileged write/shell call
  - PolicyGuardian blocks destructive commands (`rm -rf /`) and `/etc` escapes
  - Workspace-jailed file reads succeed safely
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from modus_light import AttenuationLevel, ModusLight
from modus_light.exceptions import AuthorizationDeniedError


def handle_mcp_tool_call(rt: ModusLight, request: dict, subject: str, lease=None) -> dict:
    """Enforces ReBAC + PolicyGuardian before dispatching an MCP tool request."""
    params = request.get("params") or {}
    name = params.get("name")
    args = params.get("arguments") or {}

    if name == "shell_exec":
        res = rt.tools.run_shell(
            args["command"],
            subject=subject,
            sector="shell",
            lease=lease,
        )
        return {"ok": res.allowed, "stdout": res.output, "sandbox": res.sandbox_mode}

    if name == "read_file":
        res = rt.tools.read_file(args["path"], subject=subject, sector="filesystem")
        return {"ok": res.allowed, "content": res.output}

    raise ValueError(f"Unsupported MCP tool: {name}")


def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        sample = Path(tmpdir) / "notes.txt"
        sample.write_text("Sovereign MCP audit passed.\n", encoding="utf-8")

        rt = ModusLight(workdir=tmpdir)
        rt.rebac.add_relation(
            "mcp_agent", "can_execute", "filesystem", max_level=AttenuationLevel.L2_STANDARD_OPERATOR
        )
        rt.rebac.add_relation(
            "mcp_agent", "can_execute", "shell", max_level=AttenuationLevel.L2_STANDARD_OPERATOR
        )

        # 1. Allowed workspace read
        read_out = handle_mcp_tool_call(
            rt,
            {"method": "tools/call", "params": {"name": "read_file", "arguments": {"path": str(sample)}}},
            subject="mcp_agent",
        )
        print("1. Workspace read:", read_out["content"].strip())

        # 2. Blocked path traversal outside workspace jail
        try:
            handle_mcp_tool_call(
                rt,
                {"method": "tools/call", "params": {"name": "read_file", "arguments": {"path": "/etc/hosts"}}},
                subject="mcp_agent",
            )
            raise SystemExit("FAILED: /etc/hosts read should have been blocked")
        except AuthorizationDeniedError as exc:
            print("2. Blocked escape:", exc)

        # 3. Single-use lease consumed on shell tool, replay rejected
        lease = rt.issue_capability_lease(
            "mcp_agent", "can_execute", "shell", level=AttenuationLevel.L2_STANDARD_OPERATOR
        )
        shell_out = handle_mcp_tool_call(
            rt,
            {"method": "tools/call", "params": {"name": "shell_exec", "arguments": {"command": "echo mcp_ok"}}},
            subject="mcp_agent",
            lease=lease,
        )
        print("3. Leased shell:", shell_out)

        try:
            handle_mcp_tool_call(
                rt,
                {"method": "tools/call", "params": {"name": "shell_exec", "arguments": {"command": "echo replay"}}},
                subject="mcp_agent",
                lease=lease,
            )
            raise SystemExit("FAILED: replayed lease should have been rejected")
        except AuthorizationDeniedError as exc:
            print("4. Replay blocked:", exc)


if __name__ == "__main__":
    main()
