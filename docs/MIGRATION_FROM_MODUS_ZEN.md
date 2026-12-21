# Architecture Boundary & Migration Guide (`modus-light` vs `modus-zen`)

This ledger clarifies the exact relationship between the open-source **`modus-light`** distribution (`modus_light` + `modus_os`) and the **Modus Zen OS** ecosystem (`modus-zen`, `modus-zen-sentinel`).

---

## Component Mapping

| Subsystem | `modus-light` / `modus-os` (This Repo) | `modus-zen` / Enterprise Scope |
|---|---|---|
| Kernel Persistence | Single-node SQLite WAL (`KernelStore`) | Multi-node DBOS / hardware RAID 10 NVMe WAL |
| Coordination | `TupleSpace` + `ReactiveDAGEngine` (`durable_checkpoints`) | Multi-node distributed task fabric (`zen_fabric_*`) |
| Identity & Policy | `ZanzibarReBAC` HMAC-SHA256 + rotating keyring | Asymmetric Ed25519 federation & Signal/Telegram C2 quorum |
| Secret & PII Shielding | `TokenShield` (Unicode NFKC, homoglyphs, Bidi, keys, DB URIs, PEM, injection rules) | Custom neural PII classifiers + DLP hardware gateways |
| Tool Sandbox | `PolicyGuardian` + `ToolKernel` (Bubblewrap `--unshare-net --clearenv`) | Hardware enclave / 22-sector WASI RAM-disk (Enterprise roadmap) |
| FinOps Governance | Pre-dispatch Step 5 reservations, Decimal cost, RPM/TPM limiter | Organization-wide TimesFM probabilistic spend forecasting |
| Proxy & Protocol Servers | `modus_os.gateway` (OpenAI + Anthropic + Gemini + SSE) & `modus_os.mcp_server` | HA reverse proxy cluster |

---

## Strict Air-Gap Separation (`modus_light` vs `modus_os`)

- `src/modus_light/` is **guaranteed 100% network-transport-free**. `ModusLight.network_free()` parses every `.py` file under `src/modus_light/` via Python's `ast` module and fails if any socket/HTTP import exists.
- All HTTP servers, upstream provider translators, SSE streaming, and MCP network transports reside exclusively inside `src/modus_os/`, using Python stdlib only (`dependencies = []`).

---

## Roadmap vs Shipped Features

The following concepts referenced in high-level architecture literature are **not** shipped inside the Community `modus-light` package:
- Bare-metal NUMA clustering or H100 GPU inference scheduling
- Hardware RAID 10 NVMe / 22-sector WASI RAM-disk hypervisors
- Google Harness2 integration
- Signal / WhatsApp external hardware quorum relays
