"""
End-to-End Agentic OS Upgrade Tests
===================================
Verifies durable SQLite WAL persistence, cross-process atomic tuple claiming,
PolicyGuardian & ToolKernel enforcement, Kahn DAG execution, context
compression, WorkerNode execution, and the OpenAI-compatible HTTP gateway.
"""

import json
import multiprocessing
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from modus_light import (
    ASTSkeletonizer,
    AttenuationLevel,
    CycleDetectedError,
    DAGNode,
    LifecyclePolicy,
    ModusLight,
    ReactiveDAGEngine,
    TitansSurpriseGate,
    VettingVerdict,
    WorkerNode,
)
from modus_light.exceptions import AuthorizationDeniedError, DualCustodyRequiredError
from modus_os.agent import run_agentic_loop
from modus_os.gateway import create_gateway_server


def _mp_claim_worker(db_path: str, worker_id: str, barrier, queue) -> None:
    rt = ModusLight(storage_path=db_path)
    barrier.wait(timeout=10)
    claimed = rt.claim_task(worker_id=worker_id, topic="mp_work")
    queue.put(claimed.id if claimed is not None else None)


class TestDurableSQLiteKernel(unittest.TestCase):

    def test_persistence_across_runtime_restarts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "kernel.db"
            rt1 = ModusLight(tenant_id="wal_co", spend_cap_tokens=1000, storage_path=db)
            rt1.rebac.add_relation(
                "alice", "can_execute", "analytics", max_level=AttenuationLevel.L3_PRIVILEGED_AGENT
            )
            lease = rt1.issue_capability_lease(
                "alice", "can_execute", "analytics", level=AttenuationLevel.L2_STANDARD_OPERATOR
            )
            res = rt1.authorize_step("alice", "analytics", estimated_tokens=200)
            rt1.commit_spend(140, reservation=res)
            task = rt1.submit_task("job_q", {"payload": "survives_restart"}, priority=5)

            # New process-equivalent ModusLight instance reading the same SQLite WAL
            rt2 = ModusLight(tenant_id="wal_co", spend_cap_tokens=1000, storage_path=db)
            self.assertEqual(rt2.finops.current_spend, 140)
            self.assertEqual(rt2.finops.remaining_budget, 860)
            self.assertTrue(rt2.rebac.check("alice", "can_execute", "analytics"))
            self.assertTrue(rt2.redeem_capability_lease(lease))
            # Single-use replay fails even across separate instances.
            self.assertFalse(rt2.redeem_capability_lease(lease))

            claimed = rt2.claim_task("w2", topic="job_q")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, task.id)
            self.assertTrue(rt2.complete_task(claimed.id, {"done": True}, worker_id="w2"))
            self.assertEqual(rt2.tuples.count("COMPLETED"), 1)

    def test_cross_process_atomic_tuple_claim(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "mp_kernel.db")
            seed = ModusLight(storage_path=db)
            expected = seed.submit_task("mp_work", {"n": 1})

            ctx = multiprocessing.get_context("fork")
            workers = 4
            barrier = ctx.Barrier(workers)
            queue = ctx.Queue()
            procs = [
                ctx.Process(target=_mp_claim_worker, args=(db, f"p{i}", barrier, queue))
                for i in range(workers)
            ]
            try:
                for proc in procs:
                    proc.start()
                claims = [queue.get(timeout=15) for _ in procs]
                for proc in procs:
                    proc.join(timeout=5)
                    self.assertEqual(proc.exitcode, 0)
            finally:
                for proc in procs:
                    if proc.is_alive():
                        proc.terminate()
                        proc.join(timeout=5)
                queue.close()
                queue.join_thread()

            self.assertEqual(claims.count(expected.id), 1)
            self.assertEqual(claims.count(None), workers - 1)


class TestPolicyGuardianAndToolKernel(unittest.TestCase):

    def test_command_and_path_boundaries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rt = ModusLight(workdir=tmpdir)
            v_deny, _ = rt.guardian.vet_command("rm -rf /")
            self.assertEqual(v_deny, VettingVerdict.DENY)

            v_guard, _ = rt.guardian.vet_command("git push --force origin main")
            self.assertEqual(v_guard, VettingVerdict.CONFIRM_WITH_USER)

            v_etc, _ = rt.guardian.vet_file_access("/etc/passwd", is_write=True)
            self.assertEqual(v_etc, VettingVerdict.DENY)

            with self.assertRaises(DualCustodyRequiredError):
                rt.run_tool_shell("git push --force origin main", role="admin")

    def test_tool_kernel_leased_file_ops_and_ast_gate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rt = ModusLight(workdir=tmpdir)
            rt.rebac.add_relation("dev", "can_execute", "filesystem")

            bad_write = rt.tools.write_file(
                Path(tmpdir) / "bad.py",
                "def broken(:\n",
                subject="dev",
                verify_python_ast=True,
            )
            self.assertFalse(bad_write.allowed)
            self.assertIn("AST", bad_write.error)

            lease = rt.issue_capability_lease(
                "dev", "can_execute", "filesystem", level=AttenuationLevel.L2_STANDARD_OPERATOR
            )
            good_write = rt.tools.write_file(
                Path(tmpdir) / "good.py",
                "def ok():\n    return 42\n",
                subject="dev",
                lease=lease,
            )
            self.assertTrue(good_write.allowed)
            read_back = rt.tools.read_file(Path(tmpdir) / "good.py", subject="dev")
            self.assertIn("return 42", read_back.output)

            # Replayed lease must be rejected
            with self.assertRaises(AuthorizationDeniedError):
                rt.tools.write_file(
                    Path(tmpdir) / "replay.py", "x = 1\n", subject="dev", lease=lease
                )

    def test_tool_shell_executes_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rt = ModusLight(workdir=tmpdir)
            res = rt.run_tool_shell("echo modus_os_ok", role="admin", sandbox="process")
            self.assertTrue(res.allowed)
            self.assertEqual(res.output, "modus_os_ok")
            self.assertEqual(res.sandbox_mode, "process_jail")


class TestReactiveDAGAndCompression(unittest.TestCase):

    def test_dag_cycle_detection(self):
        dag = ReactiveDAGEngine()
        dag.add_node(DAGNode("a", "A", "ta", depends_on=["b"]))
        dag.add_node(DAGNode("b", "B", "tb", depends_on=["a"]))
        with self.assertRaises(CycleDetectedError):
            dag.topological_tiers()

    def test_dag_bounded_retry_and_dependency_cancellation(self):
        rt = ModusLight(spend_cap_tokens=5000)
        attempts = {"flaky": 0}
        nodes = [
            DAGNode(
                node_id="flaky",
                title="Flaky Builder",
                topic="build",
                role="admin",
                lifecycle_policy=LifecyclePolicy.EMPIRICAL_VERIFICATION_BOUNDED,
                max_attempts=3,
                estimated_tokens=50,
            ),
            DAGNode(
                node_id="consumer",
                title="Consumer",
                topic="consume",
                role="admin",
                depends_on=["flaky"],
                estimated_tokens=50,
            ),
            DAGNode(
                node_id="failing",
                title="Failing Root",
                topic="fail",
                role="admin",
                estimated_tokens=50,
            ),
            DAGNode(
                node_id="blocked",
                title="Blocked Child",
                topic="block",
                role="admin",
                depends_on=["failing"],
                estimated_tokens=50,
            ),
        ]

        def runner(node: DAGNode, deps):
            if node.node_id == "flaky":
                attempts["flaky"] += 1
                if attempts["flaky"] < 2:
                    return False, None, "transient", 10
                return True, {"num": 7}, None, 10
            if node.node_id == "consumer":
                return True, {"doubled": deps["flaky"]["num"] * 2}, None, 10
            if node.node_id == "failing":
                return False, None, "boom", 10
            return True, {}, None, 10

        report = rt.run_dag(nodes, runner)
        self.assertEqual(report.status, "PARTIAL")
        self.assertEqual(report.results["flaky"]["attempts"], 2)
        self.assertEqual(report.results["consumer"]["result"]["doubled"], 14)
        self.assertEqual(report.results["blocked"]["status"], "CANCELLED")

    def test_context_compression(self):
        gate = TitansSurpriseGate()
        logs = "ok\n32 passed in 0.4s\nERROR: database timeout on node 2\n"
        compressed = gate.compress_logs(logs)
        self.assertIn("ERROR: database timeout", compressed)
        self.assertNotIn("32 passed", compressed)

        skel = ASTSkeletonizer.compress_python(
            "class Demo:\n    def run(self, x: int) -> int:\n        return x + 1\n"
        )
        self.assertIn("class Demo:", skel)
        self.assertIn("def run(self, x): ...", skel)
        self.assertNotIn("return x + 1", skel)


class TestWorkerNode(unittest.TestCase):

    def test_worker_processes_persistent_tuples(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "worker.db"
            producer = ModusLight(storage_path=db)
            producer.submit_task("compute", {"x": 21})

            consumer = ModusLight(storage_path=db)
            worker = WorkerNode(
                consumer,
                worker_id="w_alpha",
                topic="compute",
                handler=lambda t: {"ans": t.payload["x"] * 2},
            )
            processed = worker.run_loop(max_tasks=1, idle_exit_after=0.1)
            self.assertEqual(processed, 1)
            self.assertEqual(consumer.tuples.count("COMPLETED"), 1)


class _StubUpstreamHandler(BaseHTTPRequestHandler):
    last_request_body = {}

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        _StubUpstreamHandler.last_request_body = body
        resp = {
            "id": "stub-1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"Echoing masked: {body['messages'][0]['content']}",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
        }
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestModusGatewayE2E(unittest.TestCase):

    def _request(self, url: str, method: str = "GET", body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method, headers=headers or {}
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read().decode("utf-8")
            finally:
                exc.close()

    def test_gateway_mock_shield_finops_rebac_and_dashboard(self):
        rt = ModusLight(tenant_id="gw_test", spend_cap_tokens=300)
        srv = create_gateway_server("127.0.0.1", 0, runtime=rt, upstream_url="mock")
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, html = self._request(f"{base}/")
            self.assertEqual(code, 200)
            self.assertIn("Modus Light OS", html)

            code, health_raw = self._request(f"{base}/health")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(health_raw)["status"], "HEALTHY")

            # Unauthorized role refused (403)
            code, _ = self._request(
                f"{base}/v1/chat/completions",
                method="POST",
                headers={"Content-Type": "application/json", "X-Modus-Role": "guest"},
                body={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20},
            )
            self.assertEqual(code, 403)

            # Authorized request masks PII, clamps max_tokens, settles spend, unshields reply
            code, chat_raw = self._request(
                f"{base}/v1/chat/completions",
                method="POST",
                headers={"Content-Type": "application/json", "X-Modus-Role": "admin"},
                body={
                    "model": "modus-auto",
                    "max_tokens": 40,
                    "messages": [{"role": "user", "content": "Ping ops@example.com on 192.0.2.10"}],
                },
            )
            self.assertEqual(code, 200)
            chat = json.loads(chat_raw)
            self.assertEqual(chat["modus_kernel"]["shielded_entities"], 2)
            self.assertIn("ops@example.com", chat["choices"][0]["message"]["content"])

            # Over-budget request tripped at Step 5 kill switch (402)
            code, err_raw = self._request(
                f"{base}/v1/chat/completions",
                method="POST",
                headers={"Content-Type": "application/json", "X-Modus-Role": "admin"},
                body={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 5000},
            )
            self.assertEqual(code, 402)
            self.assertEqual(json.loads(err_raw)["error"]["type"], "spend_cap_exceeded")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gateway_forwards_clamped_and_shielded_to_upstream(self):
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _StubUpstreamHandler)
        up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        up_thread.start()
        up_url = f"http://127.0.0.1:{upstream.server_address[1]}"

        rt = ModusLight(tenant_id="proxy_test", spend_cap_tokens=1000)
        srv = create_gateway_server("127.0.0.1", 0, runtime=rt, upstream_url=up_url)
        gw_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        gw_thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, raw = self._request(
                f"{base}/v1/chat/completions",
                method="POST",
                headers={"Content-Type": "application/json", "X-Modus-Role": "admin"},
                body={
                    "model": "gpt-4o-mini",
                    "max_tokens": 100,
                    "messages": [
                        {"role": "user", "content": "secret sk-ant-live-0123456789abcdef"}
                    ],
                },
            )
            self.assertEqual(code, 200)
            # Upstream NEVER saw the raw secret!
            sent = _StubUpstreamHandler.last_request_body["messages"][0]["content"]
            self.assertNotIn("sk-ant-live-0123456789abcdef", sent)
            self.assertIn("<TOKEN_SECRET_0>", sent)
            self.assertEqual(_StubUpstreamHandler.last_request_body["max_tokens"], 100)
            # Client receives unshielded output and real billed tokens
            payload = json.loads(raw)
            self.assertIn("sk-ant-live-0123456789abcdef", payload["choices"][0]["message"]["content"])
            self.assertEqual(rt.finops.current_spend, 22)
        finally:
            srv.shutdown()
            srv.server_close()
            upstream.shutdown()
            upstream.server_close()

    def test_out_of_the_box_agentic_loop_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "agent.db"
            rt = ModusLight(
                tenant_id="agent_test",
                spend_cap_tokens=2000,
                storage_path=db,
                workdir=tmpdir,
            )
            outcome = run_agentic_loop(
                "Verify agentic OS loop",
                runtime=rt,
                upstream_url="mock",
                max_tokens=80,
            )
            self.assertEqual(outcome["status"], "COMPLETED")
            self.assertEqual(outcome["persistence"], "SQLITE_WAL")
            self.assertGreater(outcome["finops"]["consumed_tokens"], 0)
            self.assertEqual(outcome["finops"]["overdraft_amount"], 0.0)
            self.assertIn(
                outcome["results"]["inspect"]["result"]["sandbox"],
                ("bwrap", "process_jail"),
            )


if __name__ == "__main__":
    unittest.main()
