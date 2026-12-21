"""
Modus Light — Linda Tuple Space
===============================
Generative coordination tuple space based on the classic Linda model (out, in_lease, rd).
Replaces chatty quadratic O(N^2) conversational agent loops with decoupled tuple state.
Supports both zero-disk in-memory mode and durable cross-process SQLite WAL mode.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Deque, Dict, List, Optional

from .types import TaskTuple

if TYPE_CHECKING:
    from .storage import KernelStore


class TupleSpace:
    """
    Decoupled Linda Tuple Space:
    Allows agents to coordinate asynchronously through pattern-matched tuples
    without passing raw conversational transcripts over network wires.
    """

    DEFAULT_COMPLETED_RETENTION = 1000
    DEFAULT_LEASE_TIMEOUT_SECONDS = 300.0

    def __init__(
        self,
        completed_retention: int = DEFAULT_COMPLETED_RETENTION,
        lease_timeout_seconds: Optional[float] = DEFAULT_LEASE_TIMEOUT_SECONDS,
        store: Optional["KernelStore"] = None,
    ):
        self._tuples: Dict[int, TaskTuple] = {}
        self._counter = 1000
        self._completed_retention = max(0, completed_retention)
        self._lease_timeout = lease_timeout_seconds
        self.leases_reclaimed = 0
        self._completed_order: Deque[int] = deque()
        self._lock = threading.Lock()
        self._store = store

    @staticmethod
    def _row_to_tuple(row: Any) -> TaskTuple:
        return TaskTuple(
            id=int(row["id"]),
            tenant_id=row["tenant_id"],
            topic=row["topic"],
            payload=json.loads(row["payload_json"]),
            priority=int(row["priority"]),
            status=row["status"],
            lease_owner=row["lease_owner"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
            leased_at=float(row["leased_at"]) if row["leased_at"] is not None else None,
        )

    def _prune_sqlite(self, conn: Any) -> None:
        now = time.time()
        conn.execute(
            "DELETE FROM tuple_space WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
        if self._lease_timeout is None:
            return
        cur = conn.execute(
            "UPDATE tuple_space SET status = 'PENDING', lease_owner = NULL, leased_at = NULL "
            "WHERE status = 'LEASED' AND leased_at IS NOT NULL AND (? - leased_at) >= ?",
            (now, self._lease_timeout),
        )
        if cur.rowcount > 0:
            self.leases_reclaimed += int(cur.rowcount)

    def out(
        self,
        topic: str,
        payload: Dict[str, Any],
        tenant_id: str = "default",
        priority: int = 0,
        ttl_seconds: Optional[float] = None,
    ) -> TaskTuple:
        """Linda 'out': Emits a new task tuple into the space."""
        now = time.time()
        exp = (now + ttl_seconds) if ttl_seconds is not None else None

        if self._store is not None:
            payload_json = json.dumps(payload)
            with self._store.connect() as conn:
                cur = conn.execute(
                    "INSERT INTO tuple_space "
                    "(tenant_id, topic, payload_json, priority, status, lease_owner, "
                    "created_at, expires_at, leased_at) "
                    "VALUES (?, ?, ?, ?, 'PENDING', NULL, ?, ?, NULL)",
                    (tenant_id, topic, payload_json, priority, now, exp),
                )
                tid = int(cur.lastrowid)
            return TaskTuple(
                id=tid,
                tenant_id=tenant_id,
                topic=topic,
                payload=dict(payload),
                priority=priority,
                status="PENDING",
                lease_owner=None,
                created_at=now,
                expires_at=exp,
            )

        with self._lock:
            self._counter += 1
            t = TaskTuple(
                id=self._counter,
                tenant_id=tenant_id,
                topic=topic,
                payload=payload,
                priority=priority,
                status="PENDING",
                lease_owner=None,
                created_at=now,
                expires_at=exp,
            )
            self._tuples[self._counter] = t
            return t

    def rd(
        self, topic: Optional[str] = None, tenant_id: Optional[str] = None
    ) -> Optional[TaskTuple]:
        """Linda 'rd': Non-destructively inspects a matching tuple without removing it."""
        if self._store is not None:
            with self._store.connect() as conn:
                self._prune_sqlite(conn)
                row = conn.execute(
                    "SELECT * FROM tuple_space "
                    "WHERE (? IS NULL OR topic = ?) AND (? IS NULL OR tenant_id = ?) "
                    "ORDER BY priority DESC, created_at ASC, id ASC LIMIT 1",
                    (topic, topic, tenant_id, tenant_id),
                ).fetchone()
                return self._row_to_tuple(row) if row is not None else None

        with self._lock:
            self._prune_expired()
            candidates = sorted(
                self._tuples.values(),
                key=lambda x: (x.priority, -x.created_at),
                reverse=True,
            )
            for t in candidates:
                if topic and t.topic != topic:
                    continue
                if tenant_id and t.tenant_id != tenant_id:
                    continue
                return t
            return None

    def get(self, tuple_id: int) -> Optional[TaskTuple]:
        """Fetches a tuple by ID regardless of status."""
        if self._store is not None:
            with self._store.connect() as conn:
                self._prune_sqlite(conn)
                row = conn.execute(
                    "SELECT * FROM tuple_space WHERE id = ?", (tuple_id,)
                ).fetchone()
                return self._row_to_tuple(row) if row is not None else None

        with self._lock:
            self._prune_expired()
            return self._tuples.get(tuple_id)

    def in_lease(
        self,
        worker_id: str,
        topic: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Optional[TaskTuple]:
        """Linda 'in': Atomically claims an exclusive lease on a matching PENDING tuple."""
        if self._store is not None:
            now = time.time()
            with self._store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._prune_sqlite(conn)
                row = conn.execute(
                    "SELECT * FROM tuple_space "
                    "WHERE status = 'PENDING' "
                    "AND (? IS NULL OR topic = ?) AND (? IS NULL OR tenant_id = ?) "
                    "ORDER BY priority DESC, created_at ASC, id ASC LIMIT 1",
                    (topic, topic, tenant_id, tenant_id),
                ).fetchone()
                if row is None:
                    return None
                cur = conn.execute(
                    "UPDATE tuple_space SET status = 'LEASED', lease_owner = ?, leased_at = ? "
                    "WHERE id = ? AND status = 'PENDING'",
                    (worker_id, now, row["id"]),
                )
                if cur.rowcount != 1:
                    return None
                updated = conn.execute(
                    "SELECT * FROM tuple_space WHERE id = ?", (row["id"],)
                ).fetchone()
                return self._row_to_tuple(updated) if updated is not None else None

        with self._lock:
            self._prune_expired()
            candidates = sorted(
                self._tuples.values(),
                key=lambda x: (x.priority, -x.created_at),
                reverse=True,
            )
            for t in candidates:
                if t.status != "PENDING":
                    continue
                if topic and t.topic != topic:
                    continue
                if tenant_id and t.tenant_id != tenant_id:
                    continue

                t.status = "LEASED"
                t.lease_owner = worker_id
                t.leased_at = time.time()
                return t
            return None

    def complete(
        self,
        tuple_id: int,
        result_payload: Optional[Dict[str, Any]] = None,
        *,
        worker_id: str,
    ) -> bool:
        """Marks a leased tuple as completed and stores the result."""
        if self._store is not None:
            with self._store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM tuple_space WHERE id = ?", (tuple_id,)
                ).fetchone()
                if row is None or row["status"] != "LEASED" or row["lease_owner"] != worker_id:
                    return False
                payload = json.loads(row["payload_json"])
                if result_payload:
                    payload["_result"] = result_payload
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(completed_seq), 0) + 1 AS next_seq "
                    "FROM tuple_space WHERE status = 'COMPLETED'"
                ).fetchone()
                next_seq = int(seq_row["next_seq"]) if seq_row else 1
                cur = conn.execute(
                    "UPDATE tuple_space SET status = 'COMPLETED', leased_at = NULL, "
                    "payload_json = ?, completed_seq = ? "
                    "WHERE id = ? AND status = 'LEASED' AND lease_owner = ?",
                    (json.dumps(payload), next_seq, tuple_id, worker_id),
                )
                if cur.rowcount != 1:
                    return False
                if self._completed_retention == 0:
                    conn.execute("DELETE FROM tuple_space WHERE status = 'COMPLETED'")
                else:
                    conn.execute(
                        "DELETE FROM tuple_space WHERE status = 'COMPLETED' AND id NOT IN ("
                        "SELECT id FROM tuple_space WHERE status = 'COMPLETED' "
                        "ORDER BY completed_seq DESC, id DESC LIMIT ?)",
                        (self._completed_retention,),
                    )
                return True

        with self._lock:
            t = self._tuples.get(tuple_id)
            if t is None:
                return False
            if t.status != "LEASED":
                return False
            if t.lease_owner != worker_id:
                return False

            t.status = "COMPLETED"
            t.leased_at = None
            if result_payload:
                t.payload["_result"] = result_payload

            self._completed_order.append(tuple_id)
            self._evict_surplus_completed()
            return True

    def _evict_surplus_completed(self) -> None:
        while len(self._completed_order) > self._completed_retention:
            stale_id = self._completed_order.popleft()
            self._tuples.pop(stale_id, None)

    def count(self, status: Optional[str] = None) -> int:
        """Returns the number of active tuples matching status."""
        if self._store is not None:
            with self._store.connect() as conn:
                self._prune_sqlite(conn)
                if status is None:
                    row = conn.execute("SELECT COUNT(*) AS cnt FROM tuple_space").fetchone()
                else:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM tuple_space WHERE status = ?",
                        (status,),
                    ).fetchone()
                return int(row["cnt"]) if row else 0

        with self._lock:
            self._prune_expired()
            if status is None:
                return len(self._tuples)
            return sum(1 for t in self._tuples.values() if t.status == status)

    def list_tuples(
        self, status: Optional[str] = None, limit: int = 50
    ) -> List[TaskTuple]:
        """Lists recent tuples for inspection and telemetry."""
        if self._store is not None:
            with self._store.connect() as conn:
                self._prune_sqlite(conn)
                if status is None:
                    rows = conn.execute(
                        "SELECT * FROM tuple_space ORDER BY id DESC LIMIT ?", (limit,)
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM tuple_space WHERE status = ? ORDER BY id DESC LIMIT ?",
                        (status, limit),
                    ).fetchall()
                return [self._row_to_tuple(r) for r in rows]

        with self._lock:
            self._prune_expired()
            items = list(self._tuples.values())
            if status is not None:
                items = [t for t in items if t.status == status]
            items.sort(key=lambda t: t.id, reverse=True)
            return items[:limit]

    def _prune_expired(self) -> None:
        now = time.time()
        expired_ids = [
            tid
            for tid, t in self._tuples.items()
            if t.expires_at is not None and t.expires_at <= now
        ]
        for tid in expired_ids:
            del self._tuples[tid]

        if self._lease_timeout is None:
            return
        for t in self._tuples.values():
            if t.status != "LEASED" or t.leased_at is None:
                continue
            if now - t.leased_at >= self._lease_timeout:
                t.status = "PENDING"
                t.lease_owner = None
                t.leased_at = None
                self.leases_reclaimed += 1
