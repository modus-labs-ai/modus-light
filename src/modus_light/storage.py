"""
Modus Light — Durable SQLite WAL Kernel Store
===========================================
Zero-dependency durable state backend for Linda TupleSpace, FinOps budgets,
and Zanzibar ReBAC grants/leases using SQLite Write-Ahead Logging (WAL).

All writes serialize through SQLite transactions, enabling safe cross-process
worker coordination and crash recovery with zero external database servers.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


class KernelStore:
    """Thread-safe and process-safe SQLite WAL persistence layer."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Opens a WAL-configured connection inside a transaction."""
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA busy_timeout = 5000")
                with conn:
                    yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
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
            # Ensure tuple IDs begin past 1000 for consistency with in-memory IDs.
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='tuple_space'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('tuple_space', 1000)"
                )

    def get_or_create_secret(self, key: str, default_bytes: bytes) -> bytes:
        """Persists and returns the HMAC secret key across restarts."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                return bytes(row["value"])
            conn.execute(
                "INSERT OR IGNORE INTO kernel_meta (key, value) VALUES (?, ?)",
                (key, sqlite3.Binary(default_bytes)),
            )
            row = conn.execute(
                "SELECT value FROM kernel_meta WHERE key = ?", (key,)
            ).fetchone()
            return bytes(row["value"]) if row is not None else default_bytes

    def record_event(
        self,
        tenant_id: str,
        event_type: str,
        detail: Dict[str, Any],
        max_events: int = 500,
    ) -> None:
        """Appends a structured audit/telemetry event and bounds history."""
        with self.connect() as conn:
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
        with self.connect() as conn:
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

    def load_rebac_grants(self) -> List[Tuple[str, str, str, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT subject, relation, object_resource, max_level FROM rebac_grants"
            ).fetchall()
        return [
            (r["subject"], r["relation"], r["object_resource"], r["max_level"])
            for r in rows
        ]

    def upsert_rebac_grant(
        self, subject: str, relation: str, object_resource: str, max_level: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO rebac_grants (subject, relation, object_resource, max_level)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(subject, relation, object_resource)
                DO UPDATE SET max_level = excluded.max_level
                """,
                (subject, relation, object_resource, max_level),
            )

    def delete_rebac_grant(
        self, subject: str, relation: str, object_resource: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM rebac_grants "
                "WHERE subject = ? AND relation = ? AND object_resource = ?",
                (subject, relation, object_resource),
            )

    def consume_lease_id(self, lease_id: str, expires_at: float, now: float) -> bool:
        """Atomically claims a single-use lease ID in SQLite. Returns False on replay."""
        with self.connect() as conn:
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
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM rebac_consumed_leases WHERE expires_at <= ?", (now,)
            )
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM rebac_consumed_leases"
            ).fetchone()
            return int(row["cnt"]) if row else 0
