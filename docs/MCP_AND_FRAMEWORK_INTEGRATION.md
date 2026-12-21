# MCP & Framework Integration Guide

`modus-light` integrates with AI frameworks and coding assistants with zero external runtime dependencies via:

1. **OpenAI-Compatible Gateway** (`modus-light serve`) for OpenAI SDK, LiteLLM, Ollama, LangGraph, CrewAI, and Google Gemini OpenAI endpoints.
2. **Native JSON-RPC 2.0 MCP Firewall** (`modus-light mcp-serve`) for Antigravity CLI, Claude Code, Cursor, and custom MCP hosts.

---

## 1. Native MCP Server Configuration

### Stdio Transport (Recommended for IDE / CLI Hosts)

Add to your MCP client configuration (`.mcp.json`, Claude Code, Cursor, or Antigravity MCP settings):

```json
{
  "mcpServers": {
    "modus-light": {
      "command": "modus-light",
      "args": [
        "mcp-serve",
        "--db", "/tmp/modus_mcp.db",
        "--cap", "50000",
        "--role", "operator"
      ]
    }
  }
}
```

### Exposed Capability-Gated MCP Tools

- `modus_shield_text`: Neutralizes adversarial Unicode and masks emails/IPs/keys/cards with zero wire tokens.
- `modus_run_shell`: Runs commands inside PolicyGuardian + Zanzibar ReBAC + Bubblewrap (`--clearenv --unshare-net --unshare-pid`). Guarded commands stage a `PENDING_APPROVAL` ID in SQLite.
- `modus_read_file` & `modus_write_file`: Path-jailed filesystem access with Python AST and optional placeholder gating.
- `modus_submit_task` & `modus_runtime_health`: Enqueues Linda tuples and inspects FinOps/actor health.

### Streamable HTTP MCP Mode

```bash
modus-light mcp-serve --http-port 8788 --api-key "$MODUS_GATEWAY_API_KEY" --db /var/lib/modus/kernel.db
```

---

## 2. Google Gemini / OpenAI SDK / Ollama Proxy Setup

Point any OpenAI-compatible client at `http://127.0.0.1:8787/v1`:

```bash
# Forward through Modus Gateway to Gemini OpenAI-compatible endpoint
export MODUS_UPSTREAM_API_KEY="$GEMINI_API_KEY"
export MODUS_GATEWAY_API_KEY="local-dev-gateway-secret"
modus-light serve \
  --upstream https://generativelanguage.googleapis.com/v1beta/openai \
  --strict-auth \
  --db /tmp/modus_gateway.db
```

Then configure your SDK:

- `OPENAI_BASE_URL=http://127.0.0.1:8787/v1`
- `OPENAI_API_KEY=local-dev-gateway-secret`
- Include `X-Modus-Role: operator` (or a signed `X-Modus-Identity` header).

See runnable examples in [`examples/integrations/`](../examples/integrations):

- [`examples/integrations/openai_sdk_guard.py`](../examples/integrations/openai_sdk_guard.py)
- [`examples/integrations/ollama_litellm_proxy.py`](../examples/integrations/ollama_litellm_proxy.py)
- [`examples/integrations/mcp_tool_firewall.py`](../examples/integrations/mcp_tool_firewall.py)
