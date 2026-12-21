# Operator Runbook

Day-2 operations guide for single-node SQLite WAL deployments of `modus-light` and `modus-os`.

---

## 1. Inspecting Runtime Health & Prometheus Telemetry

```bash
# CLI health summary (JSON or human-readable)
modus-light status --db /var/lib/modus/kernel.db --json

# HTTP health and Prometheus metrics
curl -fsS http://127.0.0.1:8787/health
curl -fsS -H "Authorization: Bearer $MODUS_GATEWAY_API_KEY" http://127.0.0.1:8787/metrics
```

Status values:
- `HEALTHY`: Zero tripped or failed OTP actors.
- `DEGRADED`: At least one supervised actor reached `TRIPPED` or `FAILED`. `/health` returns HTTP `503`.

---

## 2. Recovering a Tripped Worker Circuit Breaker

`WorkerNode` halts polling and stops claiming tuples as soon as its OTP supervisor trips. To restore service after resolving the underlying fault:

1. Inspect logs and `status_map` via `modus-light status --db ... --json` or `GET /v1/events`.
2. Restart the fixed worker process (or call `rt.supervisor.reset_actor(actor_name)` in embedded runtimes) to clear restart history and return status to `RUNNING`.

---

## 3. Reclaiming Stale FinOps Reservations & Linda Leases

If a worker crashes mid-flight:
- **TupleSpace leases**: Automatically reclaimed to `PENDING` after `DEFAULT_LEASE_TIMEOUT_SECONDS` (300s) whenever any worker queries or claims from `tuple_space`.
- **FinOps reservations**: Stored in `finops_reservations` with `expires_at` (`MODUS_RESERVATION_TTL_SECONDS`, default 300s). Expired `ACTIVE` holds are reclaimed to `EXPIRED` automatically on the next `reserve()`, `commit_spend()`, `release()`, or `get_finops_summary()` call, or manually via `rt.finops.reclaim_expired_reservations()`.

---

## 4. Dual-Custody Approval Workflow

When a guarded command (`git push --force`, `rm -rf ...`) or `HUMAN_INTERACTIVE_HANDOFF` DAG node hits PolicyGuardian:

```bash
# List pending requests
modus-light approvals list --status PENDING --db /var/lib/modus/kernel.db

# Approve or deny as a distinct reviewer (separation of duties enforced)
modus-light approvals approve apr_1234abcd --by secops_lead --note "Verified ticket #442" --db /var/lib/modus/kernel.db
modus-light approvals deny apr_1234abcd --by secops_lead --note "Out of change window" --db /var/lib/modus/kernel.db
```

The HTTP API exposes equivalent endpoints at `GET /v1/approvals` and `POST /v1/approvals/{id}/approve|deny`.

---

## 5. Safe SQLite WAL Backup & Compaction

Never copy only `kernel.db` while `-wal` contains uncheckpointed frames. Use SQLite's online backup or checkpoint cleanly:

```bash
python3 -c '
import sqlite3
src = sqlite3.connect("/var/lib/modus/kernel.db")
dst = sqlite3.connect("/var/backups/kernel_backup.db")
src.backup(dst)
dst.close()
src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
src.close()
'
```
