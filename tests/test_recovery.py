import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from agent import demo
from planner import local, propose
from workflow import Queue, TicketDesk

ROOT = Path(__file__).resolve().parents[1]
PLAN = local("紧急：登录故障")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 100
        self.q = Queue(self.root / "jobs.sqlite", lambda: self.now)
        self.tool = TicketDesk(self.root / "desk.sqlite")

    def approved(self, budget=3):
        job = self.q.submit(PLAN, budget)
        self.q.decide(job, True)
        return job

    def test_pending_and_rejected_never_dispatch(self):
        job = self.q.submit(PLAN)
        self.assertFalse(self.q.work(job, self.tool))
        self.q.decide(job, False)
        self.assertFalse(self.q.work(job, self.tool))
        self.assertEqual(self.tool.count(), 0)
        with self.assertRaises(ValueError):
            self.q.decide(job, True)

    def test_concurrent_claim(self):
        job = self.approved()
        gate = Barrier(8)

        def worker(_):
            gate.wait(timeout=10)
            return self.q.work(job, self.tool)

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(worker, range(8)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.tool.count(), 1)
        self.assertEqual(self.q.inspect(job)["attempts"], 1)

    def test_fence_old_owner(self):
        job = self.approved()
        first, _ = self.q.claim(job)
        self.now += 30
        self.assertFalse(self.q.finish(job, first, "late"))
        second, _ = self.q.claim(job)
        self.assertNotEqual(second, first)
        self.assertFalse(self.q.finish(job, first, "old"))
        self.assertTrue(self.q.finish(job, second, "current"))
        self.assertFalse(self.q.finish(job, first, "late"))
        self.assertEqual(self.q.inspect(job)["receipt"], "current")

    def test_real_worker_exit_after_provider_commit(self):
        job = self.approved()
        child = """
import os,sys
from workflow import Queue,TicketDesk
q=Queue(sys.argv[1],lambda:100)
desk=TicketDesk(sys.argv[2])
def crash(key,plan):
    desk(key,plan)
    os._exit(23)
q.work(sys.argv[3],crash)
"""
        result = subprocess.run(
            [sys.executable, "-c", child, str(self.q.path), str(self.tool.path), job],
            cwd=ROOT,
            timeout=15,
        )
        self.assertEqual(result.returncode, 23)
        self.assertEqual(self.q.inspect(job)["state"], "running")
        self.assertEqual(self.tool.count(), 1)
        self.assertFalse(self.q.work(job, self.tool))
        self.now = 131
        self.assertTrue(self.q.work(job, self.tool))
        self.assertEqual(self.tool.count(), 1)
        self.assertEqual(self.q.inspect(job)["receipt"], "T-0001")

    def test_reconciliation_after_budget(self):
        job = self.approved(1)
        _, plan = self.q.claim(job)
        self.tool(job, plan)
        self.assertFalse(self.q.reconcile(job, self.tool))
        self.now += 31
        self.assertFalse(self.q.work(job, self.tool))
        self.assertEqual(self.q.inspect(job)["state"], "review")
        self.assertTrue(self.q.reconcile(job, self.tool))
        self.assertFalse(self.q.reconcile(job, self.tool))
        row = self.q.inspect(job)
        self.assertEqual(
            (row["attempts"], row["state"], row["receipt"]), (1, "done", "T-0001")
        )

    def test_unknown_stays_in_review(self):
        job = self.approved(1)
        self.q.claim(job)
        self.now += 31
        self.assertFalse(self.q.work(job, self.tool))
        self.assertFalse(self.q.reconcile(job, self.tool))
        self.assertEqual(self.q.inspect(job)["state"], "review")
        self.assertEqual(self.tool.count(), 0)

    def test_delayed_lookup_cannot_win_against_another_worker(self):
        job = self.approved()
        self.q.claim(job)
        self.now += 31

        class Delayed:
            def find(inner, key, plan):
                self.q.claim(key)
                self.now += 31
                return "late"

        self.assertFalse(self.q.reconcile(job, Delayed()))
        self.assertIsNone(self.q.inspect(job)["receipt"])

    def test_idempotency_payload_conflict(self):
        self.tool("7", PLAN)
        for action in (self.tool, self.tool.find):
            with self.assertRaises(ValueError):
                action("7", dict(PLAN, priority="normal"))

    def test_model_output_cannot_grant_approval(self):
        with patch.dict(
            os.environ,
            {
                "AGENT_CHAT_URL": "https://model.invalid/v1/chat/completions",
                "AGENT_MODEL": "stub",
                "AGENT_API_KEY": "local-fixture",
            },
        ):

            def response(plan):
                def send(request, timeout):
                    self.assertEqual(timeout, 30)
                    self.assertEqual(
                        json.loads(request.data)["messages"][1]["role"], "user"
                    )
                    return io.BytesIO(
                        json.dumps(
                            {"choices": [{"message": {"content": json.dumps(plan)}}]}
                        ).encode()
                    )

                return send

            with self.assertRaises(ValueError):
                propose("text", response(dict(PLAN, approve=True)))
            job = self.q.submit(propose("text", response(PLAN)))
            self.assertEqual(self.q.inspect(job)["state"], "pending")

    def test_snapshot(self):
        self.assertEqual(
            demo(), json.loads((ROOT / "examples/recovery.json").read_text())
        )

    def test_bad_inputs(self):
        for plan in (
            dict(PLAN, queue="shell"),
            dict(PLAN, title=" " * 121 + "x"),
            dict(PLAN, title="\n"),
            None,
        ):
            with self.assertRaises(ValueError):
                self.q.submit(plan)
        with self.assertRaises(ValueError):
            self.q.submit(PLAN, budget=True)
