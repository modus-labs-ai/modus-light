"""
Modus OS — Provider Adapters, SSRF Protection & Model Router
=============================================================
Zero-dependency stdlib upstream transport supporting:
- OpenAI-compatible Chat Completions (sync and SSE stream pass-through)
- Google Gemini OpenAI-compatible & native endpoints
- Anthropic `/v1/messages` translation to OpenAI Chat Completions schema
- SSRF validation (blocking link-local/cloud metadata endpoints)
- Smart ModelRouter mapping (`modus-auto`, `flash_lite`, `flash`, `pro`) + retries
"""

from __future__ import annotations

import ipaddress
import json
import os
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

MAX_UPSTREAM_RESPONSE_BYTES = 8 * 1024 * 1024  # 8 MiB response read cap
DEFAULT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_upstream_url(
    upstream_url: str, *, allow_private_upstream: Optional[bool] = None
) -> str:
    """
    Validates upstream URLs against SSRF hazards (blocks link-local metadata
    ranges such as 169.254.169.254 unconditionally, and optionally blocks
    private RFC1918 networks unless explicitly permitted).
    """
    if upstream_url == "mock":
        return "mock"
    parsed = urllib.parse.urlparse(upstream_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported upstream URL scheme/host: {upstream_url!r}")

    host = parsed.hostname.strip().lower().rstrip(".")
    if host in ("metadata.google.internal", "metadata"):
        raise ValueError(f"SSRF blocked: cloud metadata host '{host}' is forbidden.")

    allow_priv = (
        allow_private_upstream
        if allow_private_upstream is not None
        else os.environ.get("MODUS_ALLOW_PRIVATE_UPSTREAM", "1").lower() in ("1", "true", "yes")
    )

    try:
        addr = ipaddress.ip_address(host)
        addrs = [addr]
    except ValueError:
        if host in DEFAULT_LOOPBACK_HOSTS:
            return upstream_url.rstrip("/")
        addrs = []
        try:
            for info in socket.getaddrinfo(host, None):
                ip_str = info[4][0].split("%", 1)[0]
                addrs.append(ipaddress.ip_address(ip_str))
        except OSError:
            if not allow_priv:
                raise ValueError(f"SSRF blocked: unable to resolve upstream host '{host}'.")

    for raw_addr in addrs:
        addr = getattr(raw_addr, "ipv4_mapped", None) or raw_addr
        if addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            raise ValueError(f"SSRF blocked: address '{raw_addr}' is link-local or non-routable.")
        if not allow_priv and addr.is_private and not addr.is_loopback:
            raise ValueError(
                f"SSRF blocked: private upstream address '{raw_addr}' refused "
                f"(set MODUS_ALLOW_PRIVATE_UPSTREAM=1 to permit)."
            )

    return upstream_url.rstrip("/")


class ModelRouter:
    """Maps Modus logical tiers to concrete provider models with fallback candidates."""

    DEFAULT_TIERS: Dict[str, str] = {
        "modus-auto": "gemini-flash-lite-latest",
        "flash_lite": "gemini-flash-lite-latest",
        "flash": "gemini-flash-latest",
        "pro": "gemini-pro-latest",
    }

    def __init__(self, model_map: Optional[Dict[str, str]] = None):
        raw_env = (os.environ.get("MODUS_MODEL_MAP") or "").strip()
        env_map: Dict[str, str] = {}
        if raw_env:
            parsed = json.loads(raw_env)
            if isinstance(parsed, dict):
                env_map = {str(k): str(v) for k, v in parsed.items()}
        self.model_map = dict(self.DEFAULT_TIERS)
        self.model_map.update(env_map)
        if model_map:
            self.model_map.update(model_map)

    def resolve_model(
        self, requested_model: str, upstream_url: str
    ) -> str:
        """Resolves logical tiers ONLY when calling cloud/mapped providers explicitly."""
        if requested_model in self.model_map and (
            "generativelanguage.googleapis.com" in upstream_url
            or os.environ.get("MODUS_ENABLE_MODEL_ROUTER", "").lower() in ("1", "true")
        ):
            return self.model_map[requested_model]
        return requested_model


def is_anthropic_upstream(base_url: str) -> bool:
    return "anthropic.com" in base_url or base_url.rstrip("/").endswith("/messages")


def openai_to_anthropic_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """Translates OpenAI `/v1/chat/completions` JSON into Anthropic `/v1/messages`."""
    system_parts: List[str] = []
    messages: List[Dict[str, Any]] = []
    for msg in body.get("messages") or []:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            if isinstance(content, str):
                system_parts.append(content)
            continue
        mapped_role = "assistant" if role == "assistant" else "user"
        messages.append({"role": mapped_role, "content": content})

    payload: Dict[str, Any] = {
        "model": body.get("model", "claude-sonnet-4-20250514"),
        "max_tokens": int(body.get("max_tokens") or 256),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }
    if system_parts:
        payload["system"] = "\n".join(system_parts)
    if "temperature" in body:
        payload["temperature"] = body["temperature"]
    return payload


def anthropic_to_openai_response(data: Dict[str, Any], requested_model: str) -> Dict[str, Any]:
    """Normalizes Anthropic `/v1/messages` response to OpenAI schema."""
    text_chunks = [
        block.get("text", "")
        for block in (data.get("content") or [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    usage = data.get("usage") or {}
    prompt_toks = int(usage.get("input_tokens") or 0)
    comp_toks = int(usage.get("output_tokens") or 0)
    return {
        "id": data.get("id", f"chatcmpl-anth-{int(time.time() * 1000)}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": data.get("model") or requested_model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "".join(text_chunks)},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_toks,
            "completion_tokens": comp_toks,
            "total_tokens": prompt_toks + comp_toks,
        },
    }


def _resolve_chat_endpoint(base_url: str) -> Tuple[str, str]:
    """Returns `(provider_kind, endpoint_url)` for OpenAI/Gemini/Anthropic upstreams."""
    clean = base_url.rstrip("/")
    if is_anthropic_upstream(clean):
        endpoint = clean if clean.endswith("/messages") else f"{clean}/v1/messages"
        return "anthropic", endpoint
    if clean.endswith("/chat/completions"):
        return "openai", clean
    if clean.endswith("/v1") or clean.endswith("/openai"):
        return "openai", f"{clean}/chat/completions"
    return "openai", f"{clean}/v1/chat/completions"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses HTTP 3xx redirects on upstream LLM dispatches to prevent SSRF bypass."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            newurl, code, f"Upstream HTTP redirect blocked for SSRF safety ({code})", headers, fp
        )


def _open_url(
    req: urllib.request.Request, endpoint: str, timeout: float
) -> Any:
    hostname = (urllib.parse.urlparse(endpoint).hostname or "").strip().lower().rstrip(".")
    handlers = [_NoRedirectHandler()]
    if hostname in DEFAULT_LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


def dispatch_upstream_request(
    *,
    base_url: str,
    body: Dict[str, Any],
    api_key: Optional[str],
    timeout: float,
    max_retries: int = 2,
    stream: bool = False,
) -> Tuple[str, Any]:
    """
    Executes bounded retry dispatch to upstream LLM endpoints with read-size caps.
    When `stream=True` on OpenAI-compatible upstreams, returns `("openai_stream", http_response)`
    for incremental SSE consumption; otherwise returns `("json", parsed_openai_dict)`.
    """
    kind, endpoint = _resolve_chat_endpoint(base_url)
    wire_body = openai_to_anthropic_body(body) if kind == "anthropic" else dict(body)
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        if kind == "anthropic":
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {api_key}"

    encoded = json.dumps(wire_body).encode("utf-8")
    last_err: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(endpoint, data=encoded, headers=headers, method="POST")
        try:
            ctx = _open_url(req, endpoint, timeout)
            if stream and kind == "openai":
                return "openai_stream", ctx
            with ctx as resp:
                raw = resp.read(MAX_UPSTREAM_RESPONSE_BYTES + 1)
                if len(raw) > MAX_UPSTREAM_RESPONSE_BYTES:
                    raise RuntimeError("Upstream response exceeded 8 MiB safety limit")
                parsed = json.loads(raw.decode("utf-8"))
                if kind == "anthropic":
                    parsed = anthropic_to_openai_response(parsed, str(body.get("model", "")))
                return "json", parsed
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 502, 503, 504) and attempt < max_retries:
                exc.close()
                time.sleep(min(2.0, (0.2 * (2**attempt)) + random.uniform(0.0, 0.1)))
                continue
            raise
        except urllib.error.URLError as exc:
            last_err = exc
            if attempt < max_retries:
                time.sleep(min(1.5, 0.15 * (2**attempt)))
                continue
            raise

    if last_err is not None:
        raise last_err
    raise RuntimeError("Upstream request failed without diagnostic")
