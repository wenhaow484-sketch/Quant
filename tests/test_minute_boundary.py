from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_minute_snapshot_review as fixture
from quant_core import minute_boundary as review, minute_boundary_run as job, minute_boundary_store as store
from quant_core.ifind_auction_job import CHINA, ServiceError
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader


def case(key=review.PILOT, indices=(135,)):
    result = fixture.sample(key)
    for n, i in enumerate(indices):
        row = result["minutes"][i]
        delta = 1 if n % 2 == 0 else -1
        row["panda_total"]["volume"] -= delta
        row["panda_total"]["amount_cents"] -= delta * 1000
    result["episodes"] = review.episodes(result["minutes"])
    return result


def ticks(request, c):
    times = []
    fields = {k: [] for k in review.snapshot.FIELDS}
    for span in request["spans"]:
        for i in (span["first"], span["last"]):
            row = c["minutes"][i]
            times.append(str(datetime.fromisoformat(row["time"]) - timedelta(seconds=1)))
            for field in ("open", "high", "low", "latest"):
                fields[field].append(10)
            fields["amount"].append(row["ifind_total"]["amount_cents"] / 100)
            fields["volume"].append(row["ifind_total"]["volume"])
    return dict(errorcode=0, dataVol=len(times) * 6,
                tables=[dict(thscode=request["code"], time=times, table=fields)])


class Review(unittest.TestCase):
    def test_contrary_movement_and_exact_rejoin_no_time_shift(self):
        c = case(indices=(5, 135))
        request = review.request(review.PILOT, c)
        self.assertTrue(request["spans_lunch"])
        self.assertEqual([s["ifind_minus_panda_shares"] for s in request["spans"]], [1, -1])
        original = deepcopy(c)
        out = review.assess(request, c, ticks(request, c))
        self.assertEqual(out["first_boundary"], dict(supports_ifind=2))
        self.assertEqual(out["rejoined"], 2)
        self.assertTrue(out["same_vendor_as_high_frequency"])
        self.assertFalse(out["independent_trade_feed"])
        self.assertFalse(out["research_ready"])
        self.assertEqual(original, c)

    def test_reverse_evidence_ambiguous_clock_and_rejected_duplicates(self):
        c = case()
        request = review.request(review.PILOT, c)
        response = ticks(request, c)
        t = response["tables"][0]
        t["table"]["volume"][0] -= 1
        t["table"]["amount"][0] -= 10
        self.assertEqual(review.assess(request, c, response)["first_boundary"], dict(supports_panda=1))
        t["time"][0] = request["day"] + " 13:16:00"
        out = review.assess(request, c, response)
        self.assertEqual(out["first_boundary"], dict(clock_uncertain=1))
        self.assertIn("exact_boundary_tick_excluded", out["rows"][0]["flags"])
        t["time"][1] = t["time"][0]
        with self.assertRaises(ValueError):
            review.assess(request, c, response)

    def test_open_lunch_close_and_incomplete_cumulative_day(self):
        c = case(indices=(0, 119, 236))
        request = review.request(review.PILOT, c)
        self.assertEqual(review.describe([request])["flags"],
                         dict(opening_auction=1, lunch_boundary=1, not_adjacent_wall_clock_minutes=1, closing_auction=1))
        out = review.assess(request, c, ticks(request, c))
        self.assertEqual(out["first_boundary"]["clock_uncertain"], 2)
        with self.assertRaises(ValueError):
            case(indices=(239,))

    def test_cost_and_amount_tolerance(self):
        c = case()
        request = review.request(review.PILOT, c)
        self.assertEqual(request["upper"], 1194)
        data = ticks(request, c)
        table = data["tables"][0]["table"]
        table["amount"][0] += .51
        self.assertEqual(review.assess(request, c, data)["status"], "supported")
        table["amount"][0] = round(table["amount"][0] + .01, 2)
        self.assertEqual(review.assess(request, c, data)["status"], "unresolved")


class Session(fixture.Session):
    def __init__(self, data):
        super().__init__()
        self.data = data

    def post(self, url, **kwargs):
        if not url.endswith("/snap_shot"):
            return super().post(url, **kwargs)
        self.calls.append("snap_shot")
        if self.failure:
            raise ServiceError(self.failure)
        t, = [x for x in self.data["tasks"] if x["query"] == kwargs["json"]]
        result = ticks(t, self.data["cases"][t["day"], t["code"]])
        if self.mutate:
            self.mutate(result)
        return SimpleNamespace(status_code=200, json=lambda: result)


class Runner(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, raw=root / "raw", reports=root / "reports", state=root / "state")
        cases = {k: case(k) for k in [review.PILOT, ("2024-07-18", "688084.SH"), ("2025-07-04", "600107.SH")]}
        self.data = dict(source=dict(sha256=store.evidence.PARENT), cases=cases,
                         tasks=[review.request(k, v) for k, v in cases.items()])
        self.fake = Session(self.data)
        stack.enter_context(patch.object(store, "source", return_value=self.data))
        stack.enter_context(patch.dict(os.environ, {"ifind_api_access_token": "synthetic-token",
                                                   "ifind_api_refresh_token": "synthetic-refresh"}))
        self.build = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session", return_value=self.fake))
        for module in ("minute_boundary_run", "minute_crosscheck_run", "ths_index_job", "ths_history_budget"):
            stack.enter_context(patch("quant_core." + module + ".datetime", fixture.Clock))
        self.gate = dict(day="2026-12-15", ready=True)
        stack.enter_context(patch.object(job.history, "admission", return_value=self.gate))
        stack.enter_context(patch.object(job.history, "_reserves", return_value=dict(market=300)))

    def execute(self, digest=None, steps=21):
        digest = digest or job.run(self.s)["plan_sha256"]
        return job.run(self.s, write=True, plan_sha256=digest, max_steps=steps)

    def test_explicit_boolean_write(self):
        for token in ("false", 1, None):
            with self.assertRaisesRegex(ValueError, "invalid_boundary_write"):
                job.run(self.s, write=token, plan_sha256="a" * 64)

    def test_pilot_offline_gate_superseded_plan_and_budget(self):
        initial = job.run(self.s, max_steps=21)
        self.assertEqual(initial["scheduled"]["queries"], 1)
        self.assertEqual(initial["registered"]["queries"], 3)
        self.assertFalse(self.s.reports.exists())
        self.assertFalse(self.s.state.exists())
        self.assertEqual(self.execute("f" * 64)["reason"], "stale_or_exhausted_plan")
        self.gate.update(ready=False, day=None)
        self.assertEqual(self.execute(initial["plan_sha256"])["reason"], "daily_pending")
        self.gate.update(ready=True, day="2026-12-15")
        with patch.object(fixture.Clock, "current", datetime(2026, 12, 15, 20, 22, tzinfo=CHINA)):
            self.assertEqual(self.execute(initial["plan_sha256"])["reason"], "scheduled_update_due")
        with exclusive_file_lock(self.s.state / "minute_snapshot_review.lock"), self.assertRaises(RuntimeError):
            self.execute()
        with self.assertRaises(ValueError):
            job.run(self.s, max_steps=22)
        self.build.assert_not_called()
        self.fake.limit = 1
        self.assertEqual(self.execute()["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])

    def test_successful_pilot_batches_only_after_support_and_replays_earlier_receipts(self):
        self.fake.expired = True
        first = self.execute()
        self.assertEqual(first["budget"]["calls"], 1)
        self.assertEqual(first["budget"]["http_calls"], 4)
        self.assertEqual(first["budget"]["last_preflight"]["market"]["reserve"], 200300)
        self.assertEqual(first["summary"]["supports_ifind"], 1)
        with patch.object(job, "CELL_LIMIT", 1194):
            self.assertEqual(job.run(self.s, max_steps=21)["scheduled"]["queries"], 1)
        last = self.execute(first["next_plan_sha256"])
        self.assertEqual(last["status"], "processed")
        self.assertEqual(last["budget"]["calls"], 2)
        self.assertEqual(self.fake.calls.count("snap_shot"), 3)
        self.assertNotIn("synthetic", json.dumps(last))
        self.assertFalse(job.verify(self.s, first["receipt"]["sha256"])["all_requested"])
        self.assertTrue(job.verify(self.s, last["receipt"]["sha256"])["all_requested"])
        self.assertEqual(self.execute(first["next_plan_sha256"])["reason"], "stale_or_exhausted_plan")
        self.assertFalse(self.s.raw.exists())

    def test_unresolved_pilot_never_expands(self):
        self.fake.mutate = lambda d: d["tables"][0]["table"]["amount"].__setitem__(0, 135999)
        result = self.execute()
        self.assertEqual(result["reason"], "pilot_not_supported")
        self.assertIsNone(result["next_plan_sha256"])
        self.assertEqual(job.run(self.s)["blocked_by"], "pilot_not_supported")
        self.assertEqual(self.fake.calls.count("snap_shot"), 1)

    def test_failed_charge_reserved_never_retried(self):
        self.fake.failure = "authentication"
        result = self.execute()
        self.assertEqual(result["budget"]["unknown_billing_calls"], 1)
        self.assertEqual(result["budget"]["charged_or_reserved"]["market"], 1194)
        self.assertEqual(job.run(self.s)["blocked_by"], "service_failure")
        self.assertEqual(self.fake.calls, ["get_data_volume", "snap_shot"])

    def test_prior_attempt_or_other_namespace_block_before_http(self):
        with patch.object(store, "duplicate", return_value=True):
            self.assertEqual(job.run(self.s)["blocked_by"], "duplicate_or_out_of_order_request")
        path = store.request_dir(self.s, self.data["tasks"][0])
        path.mkdir(parents=True)
        (path / "attempt.json").write_text("{}")
        self.assertEqual(job.run(self.s)["blocked_by"], "unconfirmed_attempt")
        self.build.assert_not_called()

    def test_overrun_in_batch_and_tampered_reply_stop_immediately(self):
        first = self.execute()
        self.fake.mutate = lambda raw: raw.update(dataVol=1195)
        failed = self.execute(first["next_plan_sha256"])
        self.assertTrue(failed["budget"]["upper_bound_exceeded"])
        self.assertEqual(self.fake.calls.count("snap_shot"), 2)
        self.assertEqual(job.run(self.s)["blocked_by"], "invalid_snapshot")
        reader = PublicationReader(self.s)
        reader.file(reader.json(failed["receipt"])["reply"]).write_text("{}")
        with self.assertRaises(ValueError):
            job.verify(self.s, failed["receipt"]["sha256"])
        with self.assertRaises(ValueError):
            job.run(self.s)

    def test_cli_invalid_modes_and_partial_write_never_run(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_boundary.py"
        for args in (["run", "--write"], ["plan", "--write"], ["verify", "--write"],
                     ["run", "--wri", "--plan-sha256", "a" * 64], ["plan", "--max-steps", "22"]):
            result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
