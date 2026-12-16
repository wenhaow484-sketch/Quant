from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_minute_boundary as fixture
from quant_core import minute_boundary_followup as review, minute_boundary_followup_run as job
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader


def evidence():
    c = fixture.case(review.REJECTED, indices=(0, 20))
    task = review.boundary.request(review.REJECTED, c)
    reply = fixture.ticks(task, c)
    t = reply["tables"][0]
    t["time"] = [task["day"] + " 09:29:51", task["day"] + " 09:30:54", *t["time"]]
    for k, col in t["table"].items():
        t["table"][k] = [0, 0, *col] if k in ("volume", "amount") else [None, None, *col]
    reply["dataVol"] += 12
    return task, c, reply


class Reanalysis(unittest.TestCase):
    def test_prefix_preserved_and_legacy_failure_remains_reproducible(self):
        task, c, payload = evidence()
        original = deepcopy(payload)
        old, stop = review.legacy._evaluate(task, c, dict(result=payload), False)
        self.assertEqual(old["reason"], "invalid_snapshot_activity")
        self.assertEqual(stop, "invalid_snapshot")
        decision = review.assess(task, c, payload)
        self.assertEqual(len(decision["blank_prefix"]), 2)
        self.assertIsNone(decision["blank_prefix"][0]["open"])
        self.assertEqual(decision["first_trade_snapshot"]["time"], "2024-07-26 09:30:59")
        self.assertEqual(decision["original_charged_cells"], 36)
        self.assertEqual(decision["original_ticks"], 6)
        self.assertEqual(decision["first_boundary"], {"supports_ifind": 2})
        self.assertFalse(decision["imputed_prices"])
        self.assertFalse(decision["research_ready"])
        self.assertEqual(payload, original)

    def test_partial_missing_positive_blank_after_trade_and_invalid_clock_rejected(self):
        for kind in ("partial", "amount", "volume", "mixed_zero", "late", "time", "tie", "volume_type",
                     "end", "billing", "empty"):
            task, c, payload = evidence()
            t = payload["tables"][0]
            fields = t["table"]
            if kind == "partial":
                fields["latest"][0] = 10
            if kind == "amount":
                fields["amount"][1] = 1
            if kind == "volume":
                fields["volume"][0] = 1
            if kind == "mixed_zero":
                fields["amount"][0] = None
            if kind == "time":
                t["time"][0] = "2024-07-25 09:29:51"
            if kind == "tie":
                t["time"][1] = t["time"][2]
            if kind == "volume_type":
                fields["volume"][0] = False
            if kind == "late":
                for k in fields:
                    fields[k][3] = fields[k][0]
            if kind == "end":
                fields["high"][-1] = None
            if kind == "billing":
                payload["dataVol"] -= 12
            if kind == "empty":
                for k in fields:
                    fields[k] = [fields[k][0]] * len(t["time"])
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                review.assess(task, c, payload)

    def test_original_accepted_case_gives_same_outcome(self):
        c = fixture.case()
        request = review.boundary.request(review.boundary.PILOT, c)
        response = fixture.ticks(request, c)
        expected = review.boundary.assess(request, c, response)
        observed = review.assess(request, c, response)
        self.assertEqual({k: observed[k] for k in expected}, expected)
        self.assertEqual(observed["blank_prefix"], [])


class Followup(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, raw=root / "raw", reports=root / "reports", state=root / "state")
        cases = {slot[:2]: fixture.case(slot[:2], indices=indices)
                 for slot, indices in zip(review.REMAINING, [(5, 215), (4, 233)], strict=True)}
        tasks = [review.boundary.request(k, v) for k, v in cases.items()]
        task, c, raw = evidence()
        replay = dict(enabled=True, old_rejection=dict(reason="invalid_snapshot_activity"),
                      prior_summary=job.legacy._stats([]), reanalysis=review.assess(task, c, raw))
        self.data = dict(cases=cases, tasks=tasks, replay=replay, pending=tasks)
        self.fake = fixture.Session(self.data)
        stack.enter_context(patch.object(review, "source", return_value=self.data))
        stack.enter_context(patch.dict(os.environ, {"ifind_api_access_token": "synthetic-access",
                                                   "ifind_api_refresh_token": "synthetic-refresh"}))
        self.build = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session", return_value=self.fake))
        for module in ("minute_boundary_followup_run", "minute_crosscheck_run", "ths_index_job", "ths_history_budget"):
            stack.enter_context(patch("quant_core." + module + ".datetime", fixture.fixture.Clock))
        self.gate = dict(day="2026-12-15", ready=True)
        stack.enter_context(patch.object(job.legacy.history, "admission", return_value=self.gate))
        stack.enter_context(patch.object(job.legacy.history, "_reserves", return_value=dict(market=300)))

    def execute(self, digest=None, **kwargs):
        pinned = digest or job.run(self.s)["plan_sha256"]
        return job.run(self.s, write=True, plan_sha256=pinned, **kwargs)

    def test_offline_local_publication_then_only_two_fresh_windows(self):
        preflight = job.run(self.s, max_steps=2)
        self.assertEqual(preflight["estimated"]["market_cells"], 225228)
        self.assertFalse(self.s.reports.exists())
        proof = self.execute(publish_only=True)
        self.assertEqual(job.verify(self.s, proof["receipt"]["sha256"])["followup_count"], 0)
        self.build.assert_not_called()
        self.fake.expired = True
        run = self.execute(preflight["plan_sha256"], max_steps=2)
        self.assertEqual(run["status"], "processed")
        self.assertEqual(run["budget"]["http_calls"], 6)
        self.assertEqual(run["budget"]["calls"], 2)
        self.assertNotIn("synthetic", json.dumps(run))
        self.assertEqual(job.verify(self.s, run["receipt"]["sha256"])["followup_count"], 2)
        self.assertEqual(job.verify(self.s, proof["receipt"]["sha256"])["followup_count"], 0)
        self.assertEqual(self.execute()["reason"], "exhausted")
        self.assertEqual(self.fake.calls.count("snap_shot"), 2)
        self.assertFalse(self.s.raw.exists())

    def test_step_resume_stale_plan_and_tampered_reply(self):
        initial = job.run(self.s)["plan_sha256"]
        first = self.execute(initial)
        self.assertEqual(first["status"], "checkpoint")
        self.assertEqual(self.execute(initial)["reason"], "stale_plan")
        last = self.execute(first["next_plan_sha256"])
        self.assertEqual(last["budget"]["calls"], 1)
        reader = PublicationReader(self.s)
        reader.file(reader.json(last["receipt"])["followups"][0]["receipt"]).write_text("{}")
        with self.assertRaises(ValueError):
            job.verify(self.s, last["receipt"]["sha256"])
        with self.assertRaises(ValueError):
            job.run(self.s)

    def test_old_or_unsupported_never_sent(self):
        with self.assertRaises(ValueError):
            job._target(self.s, evidence()[0])
        self.data["replay"]["enabled"] = False
        self.assertEqual(self.execute()["reason"], "first_reanalysis_not_supported")
        self.data["replay"]["enabled"] = True
        with patch.object(job, "_duplicate", return_value=True):
            self.assertEqual(self.execute()["reason"], "duplicate_request")
        with exclusive_file_lock(self.s.state / "minute_boundary.lock"), self.assertRaises(RuntimeError):
            self.execute()
        self.gate.update(ready=False, day=None)
        self.assertEqual(self.execute()["reason"], "daily_pending")
        self.build.assert_not_called()

    def test_reservation_auth_error_and_no_repeat(self):
        self.fake.limit = 100
        self.assertEqual(self.execute()["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.fake.limit = 1000000
        self.fake.failure = "authentication"
        result = self.execute(max_steps=2)
        self.assertEqual(result["budget"]["unknown_billing_calls"], 1)
        self.assertEqual(result["budget"]["charged_or_reserved"]["market"], 109194)
        self.assertEqual(self.execute()["reason"], "unusable_response")
        self.assertEqual(self.fake.calls.count("snap_shot"), 1)

    def test_interrupt_before_confirmation(self):
        target = job._target(self.s, self.data["pending"][0])
        target.mkdir(parents=True)
        (target / "attempt.json").write_text("{}")
        self.assertEqual(self.execute()["reason"], "unconfirmed_attempt")
        self.build.assert_not_called()

    def test_cli_guards(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_boundary_followup.py"
        for args in (["run", "--write"], ["publish"], ["plan", "--write"], ["verify", "--write"],
                     ["run", "--wri", "--plan-sha256", "a" * 64], ["plan", "--max-steps", "3"]):
            result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
