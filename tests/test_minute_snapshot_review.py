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

from quant_core import minute_snapshot_review as review, minute_snapshot_review_run as job
from quant_core import minute_snapshot_review_store as store
from quant_core.ifind_auction_job import CHINA, ServiceError
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader


def sample(key):
    labels = review.intraday.session(key[0]).strftime("%Y-%m-%d %H:%M:%S").tolist()
    rows = []
    for n, stamp in enumerate(labels, 1):
        bar = dict(open=10, high=10, low=10, close=10, volume=100, amount=1000)
        total = dict(volume=n * 100, amount_cents=n * 100000)
        row = dict(time=stamp, panda=bar | dict(num_trades=2), ifind=bar.copy(),
                   panda_total=total, ifind_total=total.copy())
        if key == review.OPEN and n == 7:
            row["ifind"].update(open=9, low=9)
        if key == review.BOUNDARY and any(stamp[11:16] == a[3][0] for a in review.WINDOWS[2:]):
            row["panda_total"].update(volume=n * 100 - 1, amount_cents=n * 100000 - 1000)
        rows.append(row)
    return dict(minutes=rows, daily=dict(open=10, volume=24000, amt=240000),
                sources=dict(ordinary="panda", high_frequency="ifind"))


def payload(request):
    case = sample((request["day"], request["code"]))
    selected = [r for r in case["minutes"] if not request["labels"] or r["time"][11:16] in request["labels"]]
    times = []
    fields = {k: [] for k in review.FIELDS}
    for r in selected:
        t = datetime.fromisoformat(r["time"])
        times.append(str(t if t.hour == 15 else t - timedelta(seconds=1)))
        for k in ("open", "high", "low", "latest"):
            fields[k].append(10)
        fields["amount"].append(r["ifind_total"]["amount_cents"] / 100)
        fields["volume"].append(r["ifind_total"]["volume"])
    return dict(errorcode=0, dataVol=6 * len(times),
                tables=[dict(thscode=request["code"], time=times, table=fields)])


class Evidence(unittest.TestCase):
    def test_short_window_uses_strictly_before_boundary_and_half_yuan(self):
        req, case = review.task(0), sample(review.OPEN)
        data = payload(req)
        data["tables"][0]["table"]["amount"][0] -= .50
        got = review.assess(req, case, data)
        self.assertTrue(got["rows"][0]["supports_panda"])
        self.assertFalse(got["rows"][0]["supports_ifind"])
        self.assertFalse(got["research_ready"])
        data["tables"][0]["table"]["amount"][0] -= .01
        self.assertFalse(review.assess(req, case, data)["rows"][0]["supports_panda"])
        data["tables"][0]["time"][0] = req["day"] + " 09:37:00"
        self.assertIsNone(review.assess(req, case, data)["rows"][0]["snapshot"])
        self.assertTrue(job._analyse(req, case, dict(result=data))[1])

    def test_all_240_points_close_auction_and_exact_day_are_required(self):
        req, case = review.task(1), sample(review.FULL)
        data = payload(req)
        amounts = data["tables"][0]["table"]["amount"]
        amounts[8] += .50
        amounts[10] -= .50
        result = review.assess(req, case, data)
        self.assertEqual(result["status"], "cumulative_half_yuan_day_exact")
        self.assertEqual(result["summary"]["observed_endpoints"], 240)
        self.assertEqual(result["summary"]["ties_above"], 1)
        self.assertEqual(result["summary"]["ties_below"], 1)
        self.assertEqual(result["rows"][-1]["age_seconds"], 0)
        amounts[-1] += .01
        self.assertEqual(review.assess(req, case, data)["status"], "cumulative_unresolved")
        amounts[-1] -= .01
        amounts[10] -= .01
        self.assertEqual(review.assess(req, case, data)["status"], "cumulative_unresolved")
        amounts[10] += .01
        data["tables"][0]["table"]["volume"][17] += 1
        self.assertEqual(review.assess(req, case, data)["status"], "cumulative_unresolved")

    def test_eight_boundary_minutes_preserve_both_sides_no_reassignment(self):
        case = sample(review.BOUNDARY)
        for i in range(2, 6):
            req = review.task(i)
            response = payload(req)
            fields = response["tables"][0]["table"]
            fields["amount"][0] += .51
            got = review.assess(req, case, response)
            self.assertEqual(got["status"], "boundary_supports_ifind")
            self.assertEqual(got["rows"][0]["panda_minus_snapshot"]["volume"], -1)
            self.assertEqual(got["rows"][1]["ifind_minus_snapshot"]["volume"], 0)
            self.assertFalse(got["replaces_minutes"])
            fields["amount"][0] = round(fields["amount"][0] + .01, 2)
            self.assertEqual(review.assess(req, case, response)["status"], "boundary_unresolved")

    def test_bad_timestamps_units_billing_and_conflicting_ticks_are_held(self):
        req = review.task(2)
        for kind in ("clock", "order", "code", "units", "billing", "shape", "precision", "volume", "duplicate"):
            response = payload(req)
            table = response["tables"][0]
            if kind == "clock":
                table["time"][0] = "2025-01-01 09:36:59"
            elif kind == "order":
                table["time"].reverse()
            elif kind == "code":
                table["thscode"] = review.OPEN[1]
            elif kind == "units":
                response["datatype"] = [dict(itemid=k, unit="手" if k == "volume" else "") for k in review.FIELDS]
            elif kind == "billing":
                response["dataVol"] = req["upper"] + 1
            elif kind == "shape":
                table["table"]["high"].pop()
            elif kind == "precision":
                table["table"]["amount"][1] += .001
            elif kind == "volume":
                table["table"]["volume"][1] = 1
            elif kind == "duplicate":
                table["time"][1] = table["time"][0]
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                review.ticks(req, response)

    def test_identical_timestamp_is_not_counted_twice(self):
        req = review.task(0)
        data = payload(req)
        t = data["tables"][0]
        t["time"] *= 2
        for col in t["table"].values():
            col *= 2
        data["dataVol"] *= 2
        self.assertEqual(len(review.ticks(req, data)), 1)


class Clock(datetime):
    current = datetime(2026, 12, 16, 1, 10, tzinfo=CHINA)

    @classmethod
    def now(cls, tz=None):
        return cls.current


class Session:
    def __init__(self):
        self.calls = []
        self.limit = 1000000
        self.expired = False
        self.failure = self.mutate = None

    def post(self, url, **kwargs):
        name = url.split("/")[-1]
        self.calls.append(name)
        if name == "get_data_volume":
            if self.expired:
                self.expired = False
                raise ServiceError("authentication")
            stat = dict(limit=self.limit, usage=0)
            data = dict(errorcode=0, tables=dict(BasicDataStat=stat, QuotesDataStat=stat))
        elif name == "get_access_token":
            data = dict(errorcode=0, data=dict(access_token="rotated-synthetic"))
        elif name == review.ENDPOINT:
            if self.failure:
                raise ServiceError(self.failure)
            request, = [req for req in job.WINDOWS if req["query"] == kwargs["json"]]
            data = payload(request)
            if self.mutate:
                self.mutate(data)
        else:
            raise AssertionError("unexpected request")
        return SimpleNamespace(status_code=200, json=lambda: data)

    def close(self):
        pass


class Runner(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state", raw=root / "raw")
        stack.enter_context(patch.dict(os.environ, {"ifind_api_access_token": "synthetic-token",
                                                   "ifind_api_refresh_token": "synthetic-refresh"}))
        self.fake = Session()
        self.build = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session", return_value=self.fake))
        for module in ("minute_snapshot_review_run", "minute_crosscheck_run", "ths_index_job", "ths_history_budget"):
            stack.enter_context(patch("quant_core." + module + ".datetime", Clock))
        self.gate = dict(day="2026-12-15", ready=True, pending=[])
        stack.enter_context(patch.object(job.ths_history, "admission", return_value=self.gate))
        stack.enter_context(patch.object(job.ths_history, "_reserves", return_value=dict(market=300)))
        cases = {key: sample(key) for key in (review.OPEN, review.FULL, review.BOUNDARY)}
        self.source = dict(parent=dict(sha256=store.PARENT), cases=cases, deferred=[("2024-01-01", "000001.SZ")])
        stack.enter_context(patch.object(store, "source", return_value=self.source))

    def execute(self, digest=None):
        return job.run(self.s, write=True, plan_sha256=digest or job.run(self.s)["plan_sha256"])

    def test_offline_plan_stale_ledger_and_historical_duplicate_do_not_issue_business(self):
        plan = job.run(self.s)
        self.assertEqual(plan["remaining_upper"], dict(calls=6, quota_checks=6, http=24, market_cells=124836))
        self.assertEqual(plan["selected"]["upper"], 834)
        self.assertFalse(self.s.reports.exists())
        self.assertFalse(self.s.state.exists())
        self.assertEqual(self.execute("0" * 64)["reason"], "stale_or_exhausted_plan")
        self.gate.update(ready=False, day=None)
        self.assertEqual(self.execute(plan["plan_sha256"])["reason"], "daily_pending")
        self.gate.update(ready=True, day="2026-12-15")
        with exclusive_file_lock(self.s.state / "after_close.lock"), self.assertRaises(RuntimeError):
            self.execute()
        with patch.object(Clock, "current", datetime(2026, 12, 16, 20, 22, tzinfo=CHINA)):
            self.assertEqual(self.execute(plan["plan_sha256"])["reason"], "scheduled_update_due")
        legacy = self.s.raw / "ifind" / "opening_disputes" / review.OPEN[0] / "receipts"
        legacy.mkdir(parents=True)
        (legacy / "old.json").write_text(json.dumps(plan["selected"]))
        self.assertEqual(self.execute(plan["plan_sha256"])["reason"], "duplicate_or_out_of_order_snapshot")
        self.build.assert_not_called()

    def test_single_probe_refresh_readback_then_full_six_windows(self):
        self.fake.expired = True
        digest = job.run(self.s)["plan_sha256"]
        first = self.execute(digest)
        self.assertEqual(first["current"]["budget"]["http_calls"], 4)
        self.assertEqual(first["current"]["budget"]["last_preflight"]["market"]["reserve"], 200300)
        self.assertEqual(first["current"]["budget"]["charged_or_reserved"]["market"], 6)
        self.assertEqual(first["next_request"]["upper"], 119226)
        self.assertEqual(self.execute(digest)["reason"], "stale_or_exhausted_plan")
        self.assertNotIn("synthetic", json.dumps(first))
        current = first
        for _ in range(5):
            current = self.execute(current["next_plan_sha256"])
        self.assertEqual(current["status"], "processed")
        self.assertIsNone(current["next_plan_sha256"])
        self.assertTrue(job.verify(self.s, current["receipt"]["sha256"])["scope_complete"])
        self.assertEqual(job.verify(self.s, first["receipt"]["sha256"])["windows"], 1)
        self.assertEqual(self.fake.calls.count(review.ENDPOINT), 6)
        self.assertFalse(self.s.raw.exists())

    def test_quota_then_failure_reserves_max_and_never_retries(self):
        self.fake.limit = 100
        self.assertEqual(self.execute()["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.fake.limit = 1000000
        digest = job.run(self.s)["plan_sha256"]
        self.fake.failure = "authentication"
        out = self.execute(digest)
        self.assertEqual(out["current"]["budget"]["unknown_billing_calls"], 1)
        self.assertEqual(out["current"]["budget"]["charged_or_reserved"]["market"], 834)
        self.assertEqual(self.execute(digest)["reason"], "unusable_snapshot_or_billing")
        self.assertEqual(self.fake.calls.count(review.ENDPOINT), 1)

    def test_overrun_preserves_reply_and_cannot_unlock_second_query(self):
        self.fake.mutate = lambda result: result.update(dataVol=835)
        out = self.execute()
        self.assertTrue(out["current"]["budget"]["upper_bound_exceeded"])
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(job.run(self.s)["blocked_by"], "unusable_snapshot_or_billing")
        self.assertEqual(job.verify(self.s, out["receipt"]["sha256"])["windows"], 1)

    def test_attempt_without_confirmation_is_not_retried(self):
        plan = job.run(self.s)
        path = store.request_folder(self.s, plan["selected"])
        path.mkdir(parents=True)
        (path / "attempt.json").write_text("{}")
        self.assertEqual(self.execute(plan["plan_sha256"])["reason"], "unconfirmed_attempt")
        self.build.assert_not_called()

    def test_altered_source_or_tick_rejected_on_replay(self):
        out = self.execute()
        report = PublicationReader(self.s).json(out["receipt"])
        changed = deepcopy(self.source["cases"][review.OPEN])
        changed["minutes"][6]["panda"]["high"] = 11
        with patch.dict(self.source["cases"], {review.OPEN: changed}), self.assertRaises(ValueError):
            job.verify(self.s, out["receipt"]["sha256"])
        PublicationReader(self.s).file(report["reply"]).write_text("{}")
        with self.assertRaises(ValueError):
            self.execute(out["next_plan_sha256"])
        self.assertEqual(self.fake.calls.count(review.ENDPOINT), 1)

    def test_cli_requires_exact_write_and_plan(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_snapshot_review.py"
        for args in (["run"], ["run", "--write"], ["plan", "--write"], ["verify", "--write"],
                     ["run", "--wri", "--plan-sha256", "a" * 64]):
            result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
