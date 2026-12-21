# Production Security Hardening Checklist

Apply this checklist before exposing `modus-light` or `modus-os` outside loopback (`127.0.0.1`).

---

## 1. Gateway Authentication & Transport

- [ ] **Enable strict authentication**: Start `modus-light serve` with `--strict-auth` AND configure `MODUS_GATEWAY_API_KEY` (`--api-key`). Never bind `--host 0.0.0.0` without an API key.
- [ ] **Terminate TLS at a reverse proxy**: `ModusGatewayServer` speaks plain HTTP/1.1 by design; place Nginx, Caddy, or Envoy with TLS 1.3 in front of `:8787` for untrusted networks.
- [ ] **Restrict CORS origins**: Leave `MODUS_CORS_ORIGINS` unset unless browser SPAs on known origins require cross-origin access. Do not use `*` alongside bearer credentials.
- [ ] **SSRF posture**: Cloud metadata ranges (`169.254.169.254`, `fe80::/10`, `metadata.google.internal`) are blocked unconditionally. Set `MODUS_ALLOW_PRIVATE_UPSTREAM=0` when forwarding strictly to public cloud model APIs so SSRF cannot probe LAN services.

---

## 2. ReBAC & Privilege Hygiene

- [ ] **Disable default seeds in production**: Pass `seed_default_policies=False` in embedded apps, or explicitly revoke `admin` / `system` wildcard `*` grants on initial setup (revocations persist across restarts).
- [ ] **Prefer signed identities**: Authenticate callers in upstream middleware and forward `X-Modus-Identity` signed with `sign_identity_token()` rather than trusting user-supplied `X-Modus-Role` strings.
- [ ] **Enforce worker least privilege**: Run `modus-light worker` with default `--role worker`. Never pass `--allow-privileged-payload-role` unless tuple queues are strictly authenticated.

---

## 3. Sandbox & OS Isolation (`bwrap`)

- [ ] **Verify unprivileged user namespaces on Linux**: Confirm `ToolKernel.bwrap_usable()` returns `True`:
  ```bash
  bwrap --clearenv --unshare-net --unshare-pid --ro-bind / / /bin/true && echo "bwrap OK"
  ```
- [ ] **Enable `strict_sandbox=True` in high-risk hosts**: Refuses silent fallback to `process_jail` when Bubblewrap fails to start.
- [ ] **Review container hardening**: The provided `Dockerfile` runs as non-root `USER modus`, enables `--strict-auth`, and includes a `HEALTHCHECK`.

---

## 4. TokenShield & FinOps Ceilings

- [ ] Pass `reservation.max_tokens` to every upstream provider call (automatic in `/v1/chat/completions`) and keep `enforce_reservation_ceiling=True`.
- [ ] Leave `block_injections=True` active on external-facing gateways and monitor `kernel_events` for `prompt_injection_blocked` alerts.
