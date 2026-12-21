#!/usr/bin/env python3
"""
Integration Recipe: Local Ollama / LiteLLM Sovereign Proxy
==========================================================
Shows how to configure `ModusGatewayServer` in front of a local Ollama
(`http://127.0.0.1:11434`) or LiteLLM (`http://127.0.0.1:4000`) server.
By default this script spins up a local stub OpenAI-compatible server so it
runs offline without requiring Ollama to be running.
"""
import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from modus_light import ModusLight
from modus_os.gateway import create_gateway_server


class _LocalModelStub(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        user_text = body["messages"][-1]["content"]
        payload = {
            "id": "ollama-local-1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"[Local Model Saw]: {user_text}",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 14, "completion_tokens": 16, "total_tokens": 30},
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _LocalModelStub)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"

    rt = ModusLight(tenant_id="local_llm", spend_cap_tokens=1000)
    gw = create_gateway_server("127.0.0.1", 0, runtime=rt, upstream_url=upstream_url)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    gw_url = f"http://127.0.0.1:{gw.server_address[1]}/v1/chat/completions"

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(
            gw_url,
            data=json.dumps(
                {
                    "model": "qwen2.5:7b",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "Server IP is 10.20.30.40"}],
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Modus-Role": "admin"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        print("Client received (unshielded):", data["choices"][0]["message"]["content"])
        print("Budget remaining:", data["modus_kernel"]["remaining_budget_tokens"])
    finally:
        gw.shutdown()
        gw.server_close()
        upstream.shutdown()
        upstream.server_close()


if __name__ == "__main__":
    main()
