"""
Modus Light — Durable SQLite WAL Kernel Store
===========================================
Zero-dependency durable state backend for Linda TupleSpace, FinOps budgets,
Zanzibar ReBAC grants/leases, workflow checkpoints, and dual-custody approvals
using SQLite Write-Ahead Logging (WAL).

Reads run over lock-free thread-local read connections (WAL MVCC), while writes
serialize cleanly through explicit BEGIN IMMEDIATE transactions with busy_timeout
retries so multi-process worker pools never clobber shared budgets or state.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


def _close_tracked_conns(conns: List[sqlite3.Connection]) -> None:
    for conn in list(conns):
        try:
            conn.close()
        except sqlite3.Error:
            pass
    conns.clear()


class KernelStore:
    """Thread-safe and process-safe SQLite WAL persistence layer."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._read_conns: List[sqlite3.Connection] = []
        self._finalizer = weakref.finalize(self, _close_tracked_conns, self._read_conns)
        self._init_schema()

    def _open_connection(self, *, read_only: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        if read_only:
            conn.execute("PRAGMA query_only = ON")
        return conn

    def _get_read_connection(self) -> sqlite3.Connection:
        conn: Optional[sqlite3.Connection] = getattr(self._local, "read_conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        conn = self._open_connection(read_only=True)
        self._local.read_conn = conn
        self._read_conns.append(conn)
        return conn

    def close_thread_connections(self) -> None:
        """Closes thread-local read connections created by the calling thread."""
        conn: Optional[sqlite3.Connection] = getattr(self._local, "read_conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            if conn in self._read_conns:
                self._read_conns.remove(conn)
            self._local.read_conn = None

    def close(self) -> None:
        """Closes all tracked read connections cleanly."""
        _close_tracked_conns(self._read_conns)

    @contextmanager
    def read_connect(self) -> Iterator[sqlite3.Connection]:
        """Yields a WAL read-only connection without contending on the write lock."""
        conn = self._get_read_connection()
        yield conn

    @contextmanager
    def connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Opens a WAL-configured writable connection inside an atomic transaction."""
        with self._lock:
            conn = self._open_connection(read_only=False)
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                in_tx = True
                yield conn
                if in_tx:
                    conn.execute("COMMIT")
                    in_tx = False
            except BaseException:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            init_conn = self._open_connection(read_only=False)
            try:
                init_conn.execute("PRAGMA journal_mode = WAL")
            finally:
                init_conn.close()
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kernel_meta (
                    key TEXT PRIMARY KEY,
                    value BLOB NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tuple_space (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    lease_owner TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    leased_at REAL,
                    completed_seq INTEGER
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tuple_status_prio "
                "ON tuple_space(status, priority DESC, created_at ASC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tuple_topic "
                "ON tuple_space(topic, tenant_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tuple_tenant_status "
                "ON tuple_space(tenant_id, status, id DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS finops_ledger (
                    tenant_id TEXT PRIMARY KEY,
                    spend_cap_tokens INTEGER NOT NULL,
                    spent_tokens INTEGER NOT NULL DEFAULT 0,
                    reserved_tokens INTEGER NOT NULL DEFAULT 0,
                    total_requests INTEGER NOT NULL DEFAULT 0,
                    tokens_saved_estimate INTEGER NOT NULL DEFAULT 0,
                    ceiling_breaches INTEGER NOT NULL DEFAULT 0,
                    last_tier TEXT NOT NULL DEFAULT 'flash',
                    spend_usd REAL NOT NULL DEFAULT 0.0,
                    savings_usd REAL NOT NULL DEFAULT 0.0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS finops_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    tier TEXT NOT NULL DEFAULT 'flash',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_finops_res_active "
                "ON finops_reservations(tenant_id, status, expires_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rebac_grants (
                    subject TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    object_resource TEXT NOT NULL,
                    max_level TEXT NOT NULL,
                    PRIMARY KEY (subject, relation, object_resource)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rebac_consumed_leases (
                    lease_id TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kernel_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    tenant_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_kernel_events_tenant "
                "ON kernel_events(tenant_id, id DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS durable_checkpoints (
                    workflow_id TEXT NOT NULL,
                    step_key TEXT NOT NULL,
                    inputs_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_json TEXT,
                    error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (workflow_id, step_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approval_requests (
                    approval_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    action TEXT NOT NULL,
                    sector TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    approved_by TEXT,
                    decision_note TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_approvals_tenant_status "
                "ON approval_requests(tenant_id, status, created_at DESC)"
            )
            # Ensure tuple IDs begin past 1000 for consistency with in-memory IDs.
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='tuple_space'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('tuple_space', 1000)"
                )

    # ------------------------------------------------------------------
    # Metadata & Secrets
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> Optional[bytes]:
        with self.read_connect() as conn:
            row = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = ?", (key,)
            ).fetchone()
            return bytes(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: bytes) -> None:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO kernel_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, sqlite3.Binary(value)),
            )

    def increment_counter_meta(self, key: str, delta: int = 1) -> int:
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = ?", (key,)
            ).fetchone()
            current = int(bytes(row["value"]).decode("utf-8")) if row is not None else 0
            new_val = current + delta
            conn.execute(
                "INSERT INTO kernel_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, sqlite3.Binary(str(new_val).encode("utf-8"))),
            )
            return new_val

    def get_int_meta(self, key: str, default: int = 0) -> int:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return int(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return default

    def get_or_create_secret(self, key: str, default_bytes: bytes) -> bytes:
        """Persists and returns a secret key across restarts."""
        existing = self.get_meta(key)
        if existing is not None:
            return existing
        with self.connect(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO kernel_meta (key, value) VALUES (?, ?)",
                (key, sqlite3.Binary(default_bytes)),
            )
            row = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = ?", (key,)
            ).fetchone()
            return bytes(row["value"]) if row is not None else default_bytes

    # ------------------------------------------------------------------
    # Events & Telemetry
    # ------------------------------------------------------------------

    def record_event(
        self,
        tenant_id: str,
        event_type: str,
        detail: Dict[str, Any],
        max_events: int = 2000,
    ) -> None:
        """Appends a structured audit/telemetry event and bounds history."""
        with self.connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO kernel_events (ts, tenant_id, event_type, detail_json) "
                "VALUES (?, ?, ?, ?)",
                (time.time(), tenant_id, event_type, json.dumps(detail)),
            )
            if max_events > 0:
                conn.execute(
                    "DELETE FROM kernel_events WHERE id NOT IN "
                    "(SELECT id FROM kernel_events ORDER BY id DESC LIMIT ?)",
                    (max_events,),
                )

    def recent_events(
        self, limit: int = 50, tenant_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Returns the newest recorded kernel events."""
        with self.read_connect() as conn:
            if tenant_id:
                rows = conn.execute(
                    "SELECT id, ts, tenant_id, event_type, detail_json "
                    "FROM kernel_events WHERE tenant_id = ? "
                    "ORDER BY id DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, ts, tenant_id, event_type, detail_json "
                    "FROM kernel_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r["id"],
                "ts": r["ts"],
                "tenant_id": r["tenant_id"],
                "event_type": r["event_type"],
                "detail": json.loads(r["detail_json"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # ReBAC Persistence & Cross-Process Version Sync
    # ------------------------------------------------------------------

    def get_rebac_version(self) -> int:
        return self.get_int_meta("rebac_version", 0)

    def _bump_rebac_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM kernel_meta WHERE key = 'rebac_version'"
        ).fetchone()
        cur = int(bytes(row["value"]).decode("utf-8")) if row is not None else 0
        nxt = cur + 1
        conn.execute(
            "INSERT INTO kernel_meta (key, value) VALUES ('rebac_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (sqlite3.Binary(str(nxt).encode("utf-8")),),
        )
        return nxt

    def bump_rebac_version(self) -> int:
        with self.connect(immediate=True) as conn:
            return self._bump_rebac_version(conn)

    def save_rebac_keyring(
        self, keyring_hex: Dict[str, str], active_kid: str
    ) -> int:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "INSERT INTO kernel_meta (key, value) VALUES ('rebac_keyring', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (sqlite3.Binary(json.dumps({"active_kid": active_kid, "keys": keyring_hex}).encode("utf-8")),),
            )
            return self._bump_rebac_version(conn)

    def load_rebac_keyring(self) -> Tuple[Dict[str, bytes], Optional[str]]:
        raw = self.get_meta("rebac_keyring")
        if raw is None:
            return {}, None
        try:
            data = json.loads(raw.decode("utf-8"))
            keys = {str(k): bytes.fromhex(str(v)) for k, v in (data.get("keys") or {}).items()}
            active_kid = str(data["active_kid"]) if data.get("active_kid") else None
            return keys, active_kid
        except (ValueError, KeyError, UnicodeDecodeError):
            return {}, None

    def is_rebac_defaults_seeded(self) -> bool:
        return self.get_meta("rebac_defaults_seeded") == b"1"

    def mark_rebac_defaults_seeded(self) -> None:
        self.set_meta("rebac_defaults_seeded", b"1")

    def load_rebac_grants(self) -> Tuple[List[Tuple[str, str, str, str]], int]:
        with self.read_connect() as conn:
            rows = conn.execute(
                "SELECT subject, relation, object_resource, max_level FROM rebac_grants"
            ).fetchall()
            vrow = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = 'rebac_version'"
            ).fetchone()
        ver = int(bytes(vrow["value"]).decode("utf-8")) if vrow is not None else 0
        return (
            [(r["subject"], r["relation"], r["object_resource"], r["max_level"]) for r in rows],
            ver,
        )

    def upsert_rebac_grant(
        self, subject: str, relation: str, object_resource: str, max_level: str
    ) -> int:
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO rebac_grants (subject, relation, object_resource, max_level)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(subject, relation, object_resource)
                DO UPDATE SET max_level = excluded.max_level
                """,
                (subject, relation, object_resource, max_level),
            )
            return self._bump_rebac_version(conn)

    def delete_rebac_grant(
        self, subject: str, relation: str, object_resource: str
    ) -> int:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM rebac_grants "
                "WHERE subject = ? AND relation = ? AND object_resource = ?",
                (subject, relation, object_resource),
            )
            return self._bump_rebac_version(conn)

    def consume_lease_id(self, lease_id: str, expires_at: float, now: float) -> bool:
        """Atomically claims a single-use lease ID in SQLite. Returns False on replay."""
        with self.connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM rebac_consumed_leases WHERE expires_at <= ?", (now,)
            )
            cur = conn.execute(
                "INSERT OR IGNORE INTO rebac_consumed_leases (lease_id, expires_at) "
                "VALUES (?, ?)",
                (lease_id, expires_at),
            )
            return cur.rowcount == 1

    def count_consumed_leases(self, now: float) -> int:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM rebac_consumed_leases WHERE expires_at <= ?", (now,)
            )
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM rebac_consumed_leases"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Atomic Multi-Process FinOps Operations (SQLite Authoritative)
    # ------------------------------------------------------------------

    def finops_ensure_tenant(self, tenant_id: str, spend_cap_tokens: int) -> None:
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO finops_ledger (
                    tenant_id, spend_cap_tokens, spent_tokens, reserved_tokens,
                    total_requests, tokens_saved_estimate, ceiling_breaches,
                    last_tier, spend_usd, savings_usd
                ) VALUES (?, ?, 0, 0, 0, 0, 0, 'flash', 0.0, 0.0)
                """,
                (tenant_id, spend_cap_tokens),
            )
            conn.execute(
                "UPDATE finops_ledger SET spend_cap_tokens = ? WHERE tenant_id = ?",
                (spend_cap_tokens, tenant_id),
            )

    def _prune_expired_reservations(
        self, conn: sqlite3.Connection, tenant_id: str, now: float
    ) -> int:
        cur = conn.execute(
            "UPDATE finops_reservations SET status = 'EXPIRED' "
            "WHERE tenant_id = ? AND status = 'ACTIVE' AND expires_at <= ?",
            (tenant_id, now),
        )
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS active_sum "
            "FROM finops_reservations WHERE tenant_id = ? AND status = 'ACTIVE'",
            (tenant_id,),
        ).fetchone()
        if cur.rowcount > 0:
            active_sum = int(row["active_sum"]) if row else 0
            conn.execute(
                "UPDATE finops_ledger SET reserved_tokens = ? WHERE tenant_id = ?",
                (active_sum, tenant_id),
            )
        return int(cur.rowcount)

    def finops_reclaim_expired(self, tenant_id: str, now: float) -> int:
        with self.connect(immediate=True) as conn:
            return self._prune_expired_reservations(conn, tenant_id, now)

    def finops_read_ledger(self, tenant_id: str, now: float) -> Dict[str, Any]:
        with self.read_connect() as conn:
            expired = conn.execute(
                "SELECT 1 FROM finops_reservations "
                "WHERE tenant_id = ? AND status = 'ACTIVE' AND expires_at <= ? LIMIT 1",
                (tenant_id, now),
            ).fetchone()
        if expired is not None:
            self.finops_reclaim_expired(tenant_id, now)
        with self.read_connect() as conn:
            row = conn.execute(
                "SELECT * FROM finops_ledger WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
            if row is None:
                return {
                    "spend_cap_tokens": 0,
                    "spent_tokens": 0,
                    "reserved_tokens": 0,
                    "total_requests": 0,
                    "tokens_saved_estimate": 0,
                    "ceiling_breaches": 0,
                    "last_tier": "flash",
                    "spend_usd": 0.0,
                    "savings_usd": 0.0,
                }
            return dict(row)

    def finops_reserve_atomic(
        self,
        *,
        tenant_id: str,
        spend_cap_tokens: int,
        reservation_id: str,
        amount: int,
        prompt_tokens: int,
        tier: str,
        now: float,
        ttl_seconds: float,
    ) -> Tuple[bool, int]:
        """Atomically checks cap and holds tokens in SQLite. Returns (ok, current_spend)."""
        with self.connect(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO finops_ledger ("
                "tenant_id, spend_cap_tokens, spent_tokens, reserved_tokens, "
                "total_requests, tokens_saved_estimate, ceiling_breaches, "
                "last_tier, spend_usd, savings_usd"
                ") VALUES (?, ?, 0, 0, 0, 0, 0, ?, 0.0, 0.0)",
                (tenant_id, spend_cap_tokens, tier),
            )
            self._prune_expired_reservations(conn, tenant_id, now)
            row = conn.execute(
                "SELECT spend_cap_tokens, spent_tokens, reserved_tokens "
                "FROM finops_ledger WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
            cap = spend_cap_tokens
            current = int(row["spent_tokens"]) + int(row["reserved_tokens"])
            if current + amount > cap:
                return False, current

            expires_at = now + max(1.0, ttl_seconds)
            conn.execute(
                """
                INSERT INTO finops_reservations (
                    reservation_id, tenant_id, amount, prompt_tokens,
                    tier, created_at, expires_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (reservation_id, tenant_id, amount, prompt_tokens, tier, now, expires_at),
            )
            conn.execute(
                "UPDATE finops_ledger SET spend_cap_tokens = ?, "
                "reserved_tokens = reserved_tokens + ?, last_tier = ? WHERE tenant_id = ?",
                (cap, amount, tier, tenant_id),
            )
            return True, current + amount

    def finops_commit_atomic(
        self,
        *,
        tenant_id: str,
        reservation_id: Optional[str],
        reservation_amount: int,
        actual_tokens: int,
        tokens_saved: int,
        tier: str,
        price_per_1k: Decimal,
        enforce_ceiling: bool,
        now: float,
    ) -> Dict[str, Any]:
        """Atomically settles a reservation (or anonymous spend) in SQLite."""
        delta_spend = (Decimal(actual_tokens) / Decimal(1000)) * price_per_1k
        delta_saved = (Decimal(tokens_saved) / Decimal(1000)) * price_per_1k

        with self.connect(immediate=True) as conn:
            self._prune_expired_reservations(conn, tenant_id, now)
            row = conn.execute(
                "SELECT * FROM finops_ledger WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO finops_ledger (tenant_id, spend_cap_tokens) VALUES (?, ?)",
                    (tenant_id, max(actual_tokens, 1)),
                )
                row = conn.execute(
                    "SELECT * FROM finops_ledger WHERE tenant_id = ?", (tenant_id,)
                ).fetchone()

            released = 0
            if reservation_id is not None:
                res_row = conn.execute(
                    "SELECT amount, status FROM finops_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if res_row is not None:
                    if res_row["status"] == "COMMITTED":
                        return {"already_settled": True}
                    if res_row["status"] in ("RELEASED", "EXPIRED"):
                        return {"inactive_status": res_row["status"]}
                    if res_row["status"] == "ACTIVE":
                        released = int(res_row["amount"])
                    conn.execute(
                        "UPDATE finops_reservations SET status = 'COMMITTED' "
                        "WHERE reservation_id = ?",
                        (reservation_id,),
                    )
            else:
                released = min(int(row["reserved_tokens"]), actual_tokens)

            breached = bool(
                enforce_ceiling
                and reservation_id is not None
                and actual_tokens > reservation_amount
            )

            new_reserved = max(0, int(row["reserved_tokens"]) - released)
            new_spent = int(row["spent_tokens"]) + actual_tokens
            new_reqs = int(row["total_requests"]) + 1
            new_saved = int(row["tokens_saved_estimate"]) + (0 if breached else tokens_saved)
            new_breaches = int(row["ceiling_breaches"]) + (1 if breached else 0)
            new_spend_usd = float(Decimal(str(row["spend_usd"])) + delta_spend)
            new_savings_usd = float(
                Decimal(str(row["savings_usd"])) + (Decimal("0") if breached else delta_saved)
            )

            conn.execute(
                """
                UPDATE finops_ledger SET
                    spent_tokens = ?,
                    reserved_tokens = ?,
                    total_requests = ?,
                    tokens_saved_estimate = ?,
                    ceiling_breaches = ?,
                    last_tier = ?,
                    spend_usd = ?,
                    savings_usd = ?
                WHERE tenant_id = ?
                """,
                (
                    new_spent,
                    new_reserved,
                    new_reqs,
                    new_saved,
                    new_breaches,
                    tier,
                    new_spend_usd,
                    new_savings_usd,
                    tenant_id,
                ),
            )
            return {
                "already_settled": False,
                "breached": breached,
                "spent_tokens": new_spent,
                "ceiling_breaches": new_breaches,
            }

    def finops_release_atomic(
        self, tenant_id: str, reservation_id: Optional[str], amount: int, now: float
    ) -> None:
        with self.connect(immediate=True) as conn:
            self._prune_expired_reservations(conn, tenant_id, now)
            released = 0
            if reservation_id is not None:
                res_row = conn.execute(
                    "SELECT amount, status FROM finops_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if res_row is not None and res_row["status"] == "ACTIVE":
                    released = int(res_row["amount"])
                    conn.execute(
                        "UPDATE finops_reservations SET status = 'RELEASED' "
                        "WHERE reservation_id = ?",
                        (reservation_id,),
                    )
            else:
                released = amount
            if released > 0:
                conn.execute(
                    "UPDATE finops_ledger "
                    "SET reserved_tokens = MAX(0, reserved_tokens - ?) "
                    "WHERE tenant_id = ?",
                    (released, tenant_id),
                )

    # ------------------------------------------------------------------
    # Durable Workflow Checkpoints
    # ------------------------------------------------------------------

    def save_checkpoint(
        self,
        workflow_id: str,
        step_key: str,
        inputs_hash: str,
        status: str,
        output: Any = None,
        error: Optional[str] = None,
    ) -> None:
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO durable_checkpoints (
                    workflow_id, step_key, inputs_hash, status, output_json, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow_id, step_key) DO UPDATE SET
                    inputs_hash = excluded.inputs_hash,
                    status = excluded.status,
                    output_json = excluded.output_json,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    workflow_id,
                    step_key,
                    inputs_hash,
                    status,
                    json.dumps(output) if output is not None else None,
                    error,
                    time.time(),
                ),
            )

    def load_checkpoint(
        self, workflow_id: str, step_key: str
    ) -> Optional[Dict[str, Any]]:
        with self.read_connect() as conn:
            row = conn.execute(
                "SELECT * FROM durable_checkpoints WHERE workflow_id = ? AND step_key = ?",
                (workflow_id, step_key),
            ).fetchone()
        if row is None:
            return None
        return {
            "workflow_id": row["workflow_id"],
            "step_key": row["step_key"],
            "inputs_hash": row["inputs_hash"],
            "status": row["status"],
            "output": json.loads(row["output_json"]) if row["output_json"] is not None else None,
            "error": row["error"],
            "updated_at": float(row["updated_at"]),
        }

    def list_checkpoints(self, workflow_id: str) -> List[Dict[str, Any]]:
        with self.read_connect() as conn:
            rows = conn.execute(
                "SELECT * FROM durable_checkpoints WHERE workflow_id = ? ORDER BY updated_at ASC",
                (workflow_id,),
            ).fetchall()
        return [
            {
                "workflow_id": r["workflow_id"],
                "step_key": r["step_key"],
                "inputs_hash": r["inputs_hash"],
                "status": r["status"],
                "output": json.loads(r["output_json"]) if r["output_json"] is not None else None,
                "error": r["error"],
                "updated_at": float(r["updated_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Dual-Custody Approval Requests
    # ------------------------------------------------------------------

    def create_approval(
        self,
        *,
        approval_id: str,
        tenant_id: str,
        subject: str,
        action: str,
        sector: str,
        resource: str,
        payload: Dict[str, Any],
        reason: str,
        ttl_seconds: Optional[float] = 3600.0,
    ) -> Dict[str, Any]:
        now = time.time()
        exp = (now + ttl_seconds) if ttl_seconds is not None else None
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO approval_requests (
                    approval_id, tenant_id, subject, action, sector, resource,
                    payload_json, reason, status, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    approval_id,
                    tenant_id,
                    subject,
                    action,
                    sector,
                    resource,
                    json.dumps(payload),
                    reason,
                    now,
                    now,
                    exp,
                ),
            )
        return self.get_approval(approval_id) or {}

    def get_approval(
        self, approval_id: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        with self.read_connect() as conn:
            if tenant_id is not None:
                row = conn.execute(
                    "SELECT * FROM approval_requests WHERE approval_id = ? AND tenant_id = ?",
                    (approval_id, tenant_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM approval_requests WHERE approval_id = ?", (approval_id,)
                ).fetchone()
        if row is None:
            return None
        return self._approval_row_to_dict(row)

    def list_approvals(
        self, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        with self.read_connect() as conn:
            clauses = []
            params: List[Any] = []
            if tenant_id:
                clauses.append("tenant_id = ?")
                params.append(tenant_id)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"SELECT * FROM approval_requests {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [self._approval_row_to_dict(r) for r in rows]

    def decide_approval(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
        note: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self.connect(immediate=True) as conn:
            if tenant_id is not None:
                cur = conn.execute(
                    "UPDATE approval_requests SET status = ?, approved_by = ?, "
                    "decision_note = ?, updated_at = ? "
                    "WHERE approval_id = ? AND tenant_id = ? AND status = 'PENDING'",
                    (status, decided_by, note, now, approval_id, tenant_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE approval_requests SET status = ?, approved_by = ?, "
                    "decision_note = ?, updated_at = ? "
                    "WHERE approval_id = ? AND status = 'PENDING'",
                    (status, decided_by, note, now, approval_id),
                )
            if cur.rowcount != 1:
                return None
        return self.get_approval(approval_id, tenant_id=tenant_id)

    @staticmethod
    def _approval_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "approval_id": row["approval_id"],
            "tenant_id": row["tenant_id"],
            "subject": row["subject"],
            "action": row["action"],
            "sector": row["sector"],
            "resource": row["resource"],
            "payload": json.loads(row["payload_json"]),
            "reason": row["reason"],
            "status": row["status"],
            "approved_by": row["approved_by"],
            "decision_note": row["decision_note"],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
        }
