"""
Modus Light — Reactive Topological DAG Engine
=============================================
Kahn's algorithm multi-tier parallel scheduler wired to Linda TupleSpace,
Zanzibar ReBAC, FinOps pre-dispatch spend gates, and bounded repair loops.
"""

from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import json
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from .exceptions import ModusError
from .types import DAGNode, DAGReport, LifecyclePolicy

if TYPE_CHECKING:
    from .client import ModusLight


class CycleDetectedError(ModusError):
    """Raised when a DAG contains circular dependencies."""
    pass


class ReactiveDAGEngine:
    """Schedules and executes dependency DAGs with zero-token tuple handoffs."""

    def __init__(self, max_concurrency: int = 4):
        if not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")
        self.max_concurrency = max_concurrency
        self.nodes: Dict[str, DAGNode] = {}

    def add_node(self, node: DAGNode) -> None:
        """Registers a node in the DAG."""
        if not node.node_id or node.node_id in self.nodes:
            raise ValueError(f"Empty or duplicate node_id: {node.node_id!r}")
        self.nodes[node.node_id] = node

    def topological_tiers(self) -> List[List[str]]:
        """Computes concurrent execution tiers using Kahn's algorithm."""
        in_degree: Dict[str, int] = {nid: 0 for nid in self.nodes}
        dependents: Dict[str, List[str]] = collections.defaultdict(list)

        for nid, node in self.nodes.items():
            for dep in node.depends_on:
                if dep not in self.nodes:
                    raise ValueError(f"Unknown dependency {dep!r} for node {nid!r}")
                dependents[dep].append(nid)
                in_degree[nid] += 1

        ready = collections.deque([nid for nid, deg in in_degree.items() if deg == 0])
        tiers: List[List[str]] = []
        visited = 0

        while ready:
            tier = sorted(ready, key=lambda nid: self.nodes[nid].priority, reverse=True)
            tiers.append(tier)
            visited += len(tier)
            ready.clear()

            next_ready: List[str] = []
            for nid in tier:
                for child in dependents[nid]:
                    in_degree[child] -= 1
                    if in_degree[child] == 0:
                        next_ready.append(child)
            ready.extend(next_ready)

        if visited < len(self.nodes):
            remaining = [nid for nid, deg in in_degree.items() if deg > 0]
            raise CycleDetectedError(f"Circular dependency detected: {remaining}")

        return tiers

    def execute(
        self,
        runtime: "ModusLight",
        executor_fn: Callable[[DAGNode, Dict[str, Any]], Tuple[bool, Any, Optional[str], int]],
        *,
        workflow_id: Optional[str] = None,
    ) -> DAGReport:
        """
        Executes the DAG tier-by-tier through ModusLight's kernel gates.

        `executor_fn(node, dep_outputs)` receives ONLY the outputs of `node.depends_on`
        (staged and claimed via Linda TupleSpace) and returns:
        `(success: bool, result: Any, error: Optional[str], actual_tokens: int)`.
        When `workflow_id` is provided alongside `runtime.store`, completed steps
        are checkpointed by `(workflow_id, node_id, inputs_hash)` for crash replay.
        """
        t0 = time.perf_counter()
        tiers = self.topological_tiers()
        run_id = workflow_id or f"dag_{uuid.uuid4().hex[:10]}"

        results: Dict[str, Dict[str, Any]] = {}
        dep_payloads: Dict[str, Any] = {}
        completed = 0
        failed = 0
        cancelled = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_concurrency) as pool:
            for tier in tiers:
                futures: Dict[concurrent.futures.Future, str] = {}
                for nid in tier:
                    node = self.nodes[nid]
                    upstream_bad = any(
                        results.get(dep, {}).get("status") in ("FAILED", "CANCELLED")
                        for dep in node.depends_on
                    )
                    if upstream_bad:
                        cancelled += 1
                        results[nid] = {
                            "status": "CANCELLED",
                            "result": None,
                            "error": "Upstream dependency failed",
                            "attempts": 0,
                            "tokens": 0,
                        }
                        continue

                    scoped_deps = {dep: dep_payloads.get(dep) for dep in node.depends_on}
                    fut = pool.submit(
                        self._run_node,
                        runtime,
                        run_id,
                        node,
                        scoped_deps,
                        executor_fn,
                        durable=workflow_id is not None,
                    )
                    futures[fut] = nid

                for fut in concurrent.futures.as_completed(futures):
                    nid = futures[fut]
                    try:
                        outcome = fut.result()
                    except Exception as exc:
                        outcome = {
                            "status": "FAILED",
                            "result": None,
                            "error": str(exc),
                            "attempts": 1,
                            "tokens": 0,
                        }
                    results[nid] = outcome
                    if outcome["status"] == "COMPLETED":
                        completed += 1
                        dep_payloads[nid] = outcome["result"]
                    else:
                        failed += 1

        status = "COMPLETED" if (failed == 0 and cancelled == 0) else (
            "PARTIAL" if completed > 0 else "FAILED"
        )
        return DAGReport(
            run_id=run_id,
            status=status,
            total_nodes=len(self.nodes),
            completed_nodes=completed,
            failed_nodes=failed,
            cancelled_nodes=cancelled,
            tiers_executed=len(tiers),
            duration_seconds=round(time.perf_counter() - t0, 4),
            results=results,
        )

    @staticmethod
    def _inputs_hash(node: DAGNode, scoped_deps: Dict[str, Any]) -> str:
        raw = json.dumps(
            {"node": node.node_id, "topic": node.topic, "deps": scoped_deps, "input": node.payload},
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _run_node(
        self,
        runtime: "ModusLight",
        run_id: str,
        node: DAGNode,
        scoped_deps: Dict[str, Any],
        executor_fn: Callable[[DAGNode, Dict[str, Any]], Tuple[bool, Any, Optional[str], int]],
        *,
        durable: bool = False,
    ) -> Dict[str, Any]:
        if node.lifecycle_policy == LifecyclePolicy.HUMAN_INTERACTIVE_HANDOFF:
            approval = None
            if hasattr(runtime, "request_approval"):
                approval = runtime.request_approval(
                    subject=node.role,
                    action=f"dag_node:{node.node_id}",
                    sector=node.sector,
                    resource=node.topic,
                    payload={"run_id": run_id, "deps": scoped_deps, "input": node.payload},
                    reason=f"HUMAN_INTERACTIVE_HANDOFF for DAG node '{node.node_id}'",
                )
            return {
                "status": "FAILED",
                "approval_status": "PENDING_APPROVAL",
                "approval_id": approval.get("approval_id") if isinstance(approval, dict) else None,
                "result": None,
                "error": "Yielded for human approval (HUMAN_INTERACTIVE_HANDOFF)",
                "attempts": 0,
                "tokens": 0,
            }

        inputs_digest = self._inputs_hash(node, scoped_deps)
        if durable and runtime.store is not None:
            cp = runtime.store.load_checkpoint(run_id, node.node_id)
            if (
                cp is not None
                and cp["status"] == "COMPLETED"
                and cp["inputs_hash"] == inputs_digest
            ):
                return {
                    "status": "COMPLETED",
                    "result": cp["output"],
                    "error": None,
                    "attempts": 0,
                    "tokens": 0,
                    "replayed": True,
                }

        attempts_allowed = (
            max(1, node.max_attempts)
            if node.lifecycle_policy == LifecyclePolicy.EMPIRICAL_VERIFICATION_BOUNDED
            else 1
        )
        total_tokens = 0
        last_err: Optional[str] = None
        worker_id = f"{run_id}:{node.node_id}"

        for attempt in range(1, attempts_allowed + 1):
            reservation = runtime.authorize_step(
                role=node.role,
                sector=node.sector,
                estimated_tokens=node.estimated_tokens,
            )
            staged = runtime.submit_task(
                topic=f"{run_id}:{node.topic}",
                payload={"node": node.node_id, "deps": scoped_deps, "input": node.payload},
                priority=node.priority,
            )
            claimed = runtime.claim_task(worker_id=worker_id, topic=f"{run_id}:{node.topic}")
            if claimed is None:
                runtime.release_reservation(reservation)
                last_err = f"Failed to claim staged tuple {staged.id}"
                continue

            committed = False
            try:
                ok, res, err, used = executor_fn(node, claimed.payload.get("deps", {}))
                actual = max(0, int(used))
                total_tokens += actual
                runtime.commit_spend(actual_tokens=actual, reservation=reservation)
                committed = True
                if ok:
                    runtime.complete_task(
                        claimed.id,
                        {"result": res, "attempt": attempt},
                        worker_id=worker_id,
                    )
                    if durable and runtime.store is not None:
                        runtime.store.save_checkpoint(
                            run_id, node.node_id, inputs_digest, "COMPLETED", output=res
                        )
                    return {
                        "status": "COMPLETED",
                        "result": res,
                        "error": None,
                        "attempts": attempt,
                        "tokens": total_tokens,
                    }
                fail_fn = getattr(runtime, "fail_task", runtime.complete_task)
                fail_fn(
                    claimed.id,
                    {"error": err or "step failed", "attempt": attempt},
                    worker_id=worker_id,
                )
                last_err = err or "Execution returned False"
            except Exception as exc:
                last_err = str(exc)
                if not committed:
                    runtime.release_reservation(reservation)
                fail_fn = getattr(runtime, "fail_task", runtime.complete_task)
                fail_fn(
                    claimed.id, {"error": last_err}, worker_id=worker_id
                )

        if durable and runtime.store is not None:
            runtime.store.save_checkpoint(
                run_id, node.node_id, inputs_digest, "FAILED", error=last_err
            )

        return {
            "status": "FAILED",
            "result": None,
            "error": last_err or "Exhausted verification attempts",
            "attempts": attempts_allowed,
            "tokens": total_tokens,
        }
