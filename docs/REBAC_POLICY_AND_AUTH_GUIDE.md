# ReBAC Policy & Authentication Guide

Modus Light enforces fine-grained access control using Google Zanzibar-style `(subject, relation, object_resource)` tuples combined with a 5-tier monotonic attenuation ceiling (`L0` to `L4`).

## Attenuation Levels

| Level | Enum | Intended Scope |
|---|---|---|
| `L0` | `L0_UNAUTHENTICATED` | Unauthenticated / zero-trust default |
| `L1` | `L1_READ_ONLY` | Read-only inspections (`read_file`, status) |
| `L2` | `L2_STANDARD_OPERATOR` | Bounded workspace execution (`shell`, `write_file`, `inference`, `tasks`) |
| `L3` | `L3_PRIVILEGED_AGENT` | Multi-turn autonomous dispatch and sub-delegation |
| `L4` | `L4_SOVEREIGN_ENCLAVE` | Full wildcards (`*`) and administrative overrides |

Authority traverses `member_of` edges using the **weakest link** rule (`Level_child <= Level_parent`). Cycles terminate cleanly without infinite recursion.

## Disabling Permissive Seeds in Production

Out of the box (`seed_default_policies=True`), a brand-new database seeds `admin -> member_of -> c_suite -> can_execute -> *` (`L4`) so demos work immediately. On existing SQLite databases, defaults are **not re-seeded** after initial bootstrap, preserving any operator revocations.

For hardened production workloads:

```python
from modus_light import AttenuationLevel, ModusLight

rt = ModusLight(
    tenant_id="prod_fin",
    seed_default_policies=False,
)
rt.rebac.add_relation("svc_reader", "can_execute", "inference", max_level=AttenuationLevel.L2_STANDARD_OPERATOR)
rt.rebac.authorize("svc_reader", "can_execute", "inference", required_level=AttenuationLevel.L2_STANDARD_OPERATOR)
```

## Multi-Process Policy Sync & Key Rotation

- **SQLite WAL sync**: When `storage_path` is enabled, grant additions and revocations bump `rebac_version` in `kernel_meta`. Any sibling process sharing the DB automatically reloads grants before evaluating `authorize()`, `effective_level()`, or `ceiling_for()`.
- **Single-use leases**: `issue_capability_lease()` generates an HMAC-SHA256 lease (`lease_id`, length-prefixed payload, expiry, `kid`). Redeeming via `redeem_capability_lease()` writes `lease_id` into `rebac_consumed_leases` atomically inside `BEGIN IMMEDIATE` so replay fails across processes.
- **Key rotation**: Calling `rt.rebac.rotate_key()` promotes a new active signing secret while retaining prior keys in memory so already-issued short-TTL leases continue verifying until expiration.

## Worker Tuple Least Privilege

Workers (`modus-light worker`) execute `task.payload["command"]` under `--role` (default `"worker"`, never `"admin"`). Privileged execution requires either an explicit `--allow-privileged-payload-role` flag or an authenticated `submitted_by` identity stamped by `POST /v1/tasks`.
