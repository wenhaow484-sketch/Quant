"""Offline validation with synthetic data, credentials and transport only."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core import minute_unit_review as job, minute_unit_review_requests as req
from quant_core import minute_unit_review_checks as check, minute_unit_review_sources as src
from quant_core import minute_intraday as minute, minute_crosscheck as daily
from quant_core.infra.locking import LockHeldError, exclusive_file_lock
from quant_core.infra.publication import PublicationReader
from quant_core.ths_history_budget import Limits
import test_minute_crosscheck as market
import test_minute_intraday as intra

CODE = market.CODE
DAYS = intra.DAYS[:2]


def item(day):
    _, bars, _ = intra.sample(day)
    plain = bars[[*minute.FIELDS, "num_trades"]]
    return dict(
        stock_code=CODE,
        day=day,
        security_id=CODE,
        daily=dict(market.DAILY),
        plain=plain,
        post=plain[["amount", "num_trades"]].copy(),
        plain_minus_daily_volume_numeric=23000,
        plain_minus_daily_amount_numeric=228000,
        auction=dict(shares=10, amount_cny="100.00"),
    )


def group(day):
    return [daily.request(day, [CODE], ep) for ep in daily.ENDPOINTS] + [minute.task(day, [CODE])]


class Scope(unittest.TestCase):
    def test_capped_batches_skip_exactly_one_high_frequency_and_count(self):
        groups = {d: [f"{600000 + i:06d}.SH" for i in range(n)] for d, n in src.DAYS.items()}
        groups[src.REUSED[0]][-1] = src.REUSED[1]
        batches = src.tasks(groups)
        cost = req.controls._cost(batches)
        self.assertEqual((cost["business_calls"], cost["market"], cost["basic"]), (24, 736020, 509))
        self.assertEqual(sum(batch[-1]["upper"] for batch in batches), 732960)
        for g in batches:
            self.assertEqual(len({t["day"] for t in g}), 1)
            self.assertTrue(all(len(t["codes"]) <= 100 for t in g))
            for t in g[1:]:
                self.assertNotIn(src.REUSED[1], t["codes"])
        first = req.select(dict(batches=batches), {}, [t for g in batches for t in g])
        self.assertEqual(first, batches[:1])
        self.assertEqual(req.controls._cost(first)["cells"], 4341)
        rest = req.select(dict(batches=batches), {}, [t for g in batches[1:] for t in g])
        self.assertLessEqual(req.controls._cost(rest)["market"], Limits().max_market_cells)
        self.assertGreater(req.controls._cost(rest + [batches[-1]])["market"], Limits().max_market_cells)
        groups[src.REUSED[0]].pop()
        with self.assertRaises(ValueError):
            src.tasks(groups)

    def test_never_fill_first_or_last_shortfall(self):
        row = item(DAYS[0])
        row["plain"].loc[239, ["volume", "amount", "num_trades"]] = 0
        row["plain_minus_daily_volume_numeric"] = -100
        row["daily"].update(volume=24000, amt=240000)
        result = check._align(row, intra.sample(DAYS[0])[2])
        self.assertTrue(result["final_ifind_shares_equal_plain_shortfall"])
        self.assertTrue(result["final_ifind_amount_matches_numeric_shortfall"])
        self.assertEqual(result["selected_first_last_and_differences"][-1]["plain_native"]["volume"], 0)
        self.assertEqual(row["plain"].volume.sum(), 23900)

    def test_auction_alignment_is_diagnostic_only(self):
        row = item(DAYS[0])
        row["daily"].update(volume=24000, amt=240000)
        hf = intra.sample(DAYS[0])[2]
        hf["table"]["volume"][0] -= 10
        hf["table"]["amount"][0] -= 100
        result = check._align(row, hf)
        self.assertTrue(result["first_and_day_gap_equal_auction_shares"])
        self.assertEqual(result["ifind_shares"], 23990)
        self.assertEqual(result["frozen_minus_ifind_cents"], 10000)

    def test_query_overlap_distinguishes_short_window(self):
        task = minute.task(DAYS[0], [CODE])
        body = task["query"]
        self.assertTrue(req._duplicate(task, minute.ENDPOINT, body))
        self.assertFalse(req._duplicate(task, minute.ENDPOINT, body | dict(endtime=body["starttime"])))
        self.assertFalse(req._duplicate(task, minute.ENDPOINT, body | dict(codes="000002.SZ")))


class Runner(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(
            warehouse=root, reports=root / "reports", raw=root / "raw", state=root / "state"
        )
        self.fake = intra.Session()
        self.fake.limit = 100000
        stack.enter_context(
            patch.dict(
                os.environ,
                {"ifind_api_access_token": "synthetic-token", "ifind_api_refresh_token": "synthetic-refresh"},
            )
        )
        self.guard = stack.enter_context(
            patch("quant_core.ifind_auction_job.new_guarded_session", return_value=self.fake)
        )
        for mod in (
            "minute_crosscheck_run",
            "minute_unit_review_requests",
            "ths_history_budget",
            "ths_index_job",
        ):
            stack.enter_context(patch("quant_core." + mod + ".datetime", market.Clock))
        self.gate = stack.enter_context(
            patch.object(req.ths_history, "admission", return_value=dict(ready=True, day="2026-12-15"))
        )
        stack.enter_context(
            patch.object(req.ths_history, "_reserves", return_value=dict(market=80, basic=100, auction=30))
        )
        stack.enter_context(patch.object(src, "load", side_effect=self.data))

    def data(self, s):
        return dict(
            inputs=dict(test=True),
            reader=PublicationReader(s),
            batches=[group(d) for d in DAYS],
            groups={d: {CODE: item(d)} for d in DAYS},
            archive={},
        )

    def execute(self):
        return job.run(self.s, write=True, plan_sha256=job.run(self.s)["plan_sha256"])

    def test_plan_and_stale_selection_are_offline(self):
        plan = job.run(self.s)
        self.assertEqual(plan["scheduled_days"], DAYS[:1])
        self.assertFalse(self.s.reports.exists())
        self.assertFalse(self.s.state.exists())
        stale = job.run(self.s, write=True, plan_sha256="0" * 64)
        self.assertEqual(stale["status"], "blocked")
        self.guard.assert_not_called()

    def test_metered_pilot_and_old_run_replay(self):
        initial = job.run(self.s)
        first = self.execute()
        self.assertEqual(first["pilot"], "passed")
        self.assertEqual(first["actual"]["calls"], 3)
        self.assertEqual(first["actual"]["http_calls"], 6)
        self.assertEqual(first["actual"]["last_preflight"]["basic"]["queued_reserve"], 130)
        self.assertEqual(first["actual"]["last_preflight"]["market"]["queued_reserve"], 80)
        self.assertFalse(first["complete"])
        self.assertFalse(first["units_recovered"])
        self.assertEqual(job.run(self.s, write=True, plan_sha256=initial["plan_sha256"])["status"], "blocked")
        second = self.execute()
        self.assertTrue(second["complete"])
        self.assertEqual(second["summary"]["full_evidence"], 2)
        self.assertEqual(second["summary"]["admitted_sessions"], 0)
        self.assertTrue(job.verify(self.s, second["receipt"]["sha256"])["complete"])
        self.assertFalse(job.verify(self.s, first["receipt"]["sha256"])["complete"])
        self.assertEqual(job.run(self.s)["scheduled_upper"]["business_calls"], 0)
        self.assertEqual(len(self.fake.calls), 12)
        self.assertNotIn("synthetic-token", json.dumps(second))

    def test_quota_block_never_sends(self):
        self.fake.limit = 20
        result = self.execute()
        self.assertEqual(result["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.assertFalse(list(self.s.reports.rglob("attempt.json")))

    def test_incomplete_request_blocks_resend(self):
        self.fake.fail = daily.MARKET
        result = self.execute()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["actual"]["unknown_billing_calls"], 1)
        self.assertEqual(len(result["uncertain_files"]), 2)
        self.assertEqual(job.run(self.s)["blocked_by"], "uncertain_previous_attempt")
        self.assertEqual(self.fake.calls.count(daily.MARKET), 1)
        self.assertFalse(job.verify(self.s, result["receipt"]["sha256"])["complete"])
        (self.s.warehouse / result["uncertain_files"][-1]["path"]).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            job.verify(self.s, result["receipt"]["sha256"])

    def test_invalid_clock_after_daily_checks_is_held(self):
        def change(payload):
            if payload.get("dataVol") == 1440:
                payload["tables"][0]["time"].pop()

        self.fake.mutate = change
        result = self.execute()
        self.assertFalse(result["complete"])
        self.assertEqual(result["summary"]["independent_daily"], 1)
        self.assertEqual(result["summary"]["high_frequency"], 0)
        self.assertEqual(job.run(self.s)["blocked_by"], "uncertain_previous_attempt")

    def test_noncomparable_pilot_stops_followups(self):
        def change(payload):
            if payload.get("dataVol") == 1440:
                payload["tables"][0]["table"]["volume"] = [50] * 240

        self.fake.mutate = change
        result = self.execute()
        self.assertEqual(result["pilot"], "unresolved")
        self.assertEqual(job.run(self.s)["blocked_by"], "pilot_not_comparable")
        self.assertEqual(len(self.fake.calls), 6)

    def test_corrupt_comparison_refused(self):
        result = self.execute()
        doc = PublicationReader(self.s).json(result["receipt"])
        path = self.s.warehouse / doc["comparisons"][0]["path"]
        path.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            job.verify(self.s, result["receipt"]["sha256"])

    def test_external_overlap_or_partial_marker_holds_plan(self):
        t = group(DAYS[0])[0]
        path = self.s.reports / src.minute_source.KIND / "crosscheck_v1" / "requests" / DAYS[0] / "sample"
        path.mkdir(parents=True)
        (path / "attempt.json").write_text(json.dumps(dict(request=t)), encoding="utf8")
        self.assertEqual(job.run(self.s)["blocked_by"], "external_request_overlap")
        req.folder(self.s, t).mkdir(parents=True)
        self.assertEqual(job.run(self.s)["blocked_by"], "uncertain_previous_attempt")
        self.guard.assert_not_called()

    def test_lock_and_close_pending(self):
        with exclusive_file_lock(self.s.state / "after_close.lock"), self.assertRaises(LockHeldError):
            self.execute()
        self.gate.return_value = dict(ready=False, day=None)
        self.assertEqual(job.run(self.s)["blocked_by"], "closing_pending")
        self.guard.assert_not_called()

    def test_explicit_cli_flags(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "minute_unit_review.py"
        for args in (
            ["run"],
            ["run", "--write"],
            ["plan", "--write"],
            ["run", "--wri", "--plan-sha256", "f" * 64],
            ["verify"],
        ):
            proc = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(proc.returncode, 2)
