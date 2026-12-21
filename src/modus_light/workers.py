"""
Modus Light — Cross-Process Worker Runner
=========================================
Supervised worker loop that claims tuples from Linda TupleSpace (in-memory
or durable SQLite WAL), executes handlers under OTP supervision, and closes
leases atomically.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from .types import ActorSpec, TaskTuple

if TYPE_CHECKING:
    from .client import ModusLight


class WorkerNode:
    """Supervised worker pulling tasks from ModusLight's Linda TupleSpace."""

    def __init__(
        self,
        runtime: "ModusLight",
        worker_id: str,
        topic: Optional[str],
        handler: Callable[[TaskTuple], Dict[str, Any]],
        max_restarts: int = 3,
    ):
        self.runtime = runtime
        self.worker_id = worker_id
        self.topic = topic
        self.handler = handler
        self.actor_name = f"worker_{worker_id}"
        self.last_stop_reason: Optional[str] = None
        self.runtime.supervisor.register_actor(
            ActorSpec(
                name=self.actor_name,
                role="tuple_worker",
                restart_policy="transient",
                max_restarts=max_restarts,
            ),
            self._execute_tuple,
        )

    def _is_tripped(self) -> bool:
        status_map = self.runtime.supervisor.get_status().get("status_map", {})
        return status_map.get(self.actor_name) == "TRIPPED"

    def _execute_tuple(self, tuple_item: TaskTuple) -> Dict[str, Any]:
        return self.handler(tuple_item)

    def run_once(self) -> Optional[Dict[str, Any]]:
        """Claims and processes at most one matching tuple."""
        if self._is_tripped():
            self.last_stop_reason = "CIRCUIT_BREAKER_TRIPPED"
            return None

        claimed = self.runtime.claim_task(worker_id=self.worker_id, topic=self.topic)
        if claimed is None:
            return None

        try:
            result = self.runtime.supervisor.execute_actor(self.actor_name, claimed)
            self.runtime.complete_task(claimed.id, result, worker_id=self.worker_id)
            return {"tuple_id": claimed.id, "status": "COMPLETED", "result": result}
        except Exception as exc:
            if hasattr(self.runtime, "fail_task"):
                self.runtime.fail_task(
                    claimed.id, {"error": str(exc)}, worker_id=self.worker_id
                )
            else:
                self.runtime.complete_task(
                    claimed.id, {"error": str(exc)}, worker_id=self.worker_id
                )
            if self._is_tripped():
                self.last_stop_reason = "CIRCUIT_BREAKER_TRIPPED"
            return {"tuple_id": claimed.id, "status": "FAILED", "error": str(exc)}

    def run_loop(
        self,
        max_tasks: Optional[int] = None,
        poll_interval: float = 0.25,
        idle_exit_after: Optional[float] = None,
    ) -> int:
        """Runs a polling worker loop until max_tasks, idle_exit_after, or breaker trip."""
        processed = 0
        last_work = time.monotonic()

        while True:
            if self._is_tripped():
                self.last_stop_reason = "CIRCUIT_BREAKER_TRIPPED"
                return processed
            outcome = self.run_once()
            if self._is_tripped() and outcome is None:
                return processed
            if outcome is not None:
                processed += 1
                last_work = time.monotonic()
                if max_tasks is not None and processed >= max_tasks:
                    return processed
                if self._is_tripped():
                    return processed
                continue

            if idle_exit_after is not None and (time.monotonic() - last_work) >= idle_exit_after:
                return processed
            time.sleep(poll_interval)
