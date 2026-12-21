#!/usr/bin/env python3
"""
Integration Recipe: Drop-In OpenAI-Compatible FinOps & TokenShield Guard
========================================================================
Demonstrates pointing any OpenAI-compatible client (`openai` SDK, LangGraph,
CrewAI, or stdlib HTTP) at `modus-light serve`:

    from openai import OpenAI
    client = OpenAI(
        base_url="http://127.0.0.1:8787/v1",
        api_key="unused",
        default_headers={"X-Modus-Role": "admin", "X-Modus-Sector": "support"},
    )

Runs completely standalone with zero external packages using the built-in mock.
"""
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from modus_light import ModusLight
from modus_os.gateway import create_gateway_server


def post_chat(url: str, role: str, prompt: str, max_tokens: int) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(
            {
                "model": "modus-auto",
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Modus-Role": role},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main():
    rt = ModusLight(tenant_id="openai_recipe", spend_cap_tokens=400)
    srv = create_gateway_server("127.0.0.1", 0, runtime=rt, upstream_url="mock")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"

    try:
        code, ok = post_chat(
            endpoint,
            role="admin",
            prompt="Email invoice to billing@acme.test with key sk-ant-live-0123456789abcdef",
            max_tokens=80,
        )
        print(f"1. Normal call HTTP {code}: shielded={ok['modus_kernel']['shielded_entities']}")

        code, blocked = post_chat(
            endpoint,
            role="admin",
            prompt="Trigger runaway generation loop",
            max_tokens=2000,
        )
        print(f"2. Runaway call HTTP {code}: {blocked['error']['type']}")
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
