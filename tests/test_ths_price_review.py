from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core import ths_index_store as store, ths_price_review as audit, ths_price_review_run as job
from quant_core.config import load_settings
from quant_core.ifind_auction_job import CHINA, ServiceError
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader

DAY = audit.DAYS[0]
BEFORE = dict(pre_close=100, open=None, high=None, low=None, close=100, volume=None, amount=None)


def reply(day=DAY):
    fields = dict(pre_close=[100], open=[101], high=[102], low=[99], close=[100], volume=[123], amt=[12345])
    return dict(errorcode=0, dataVol=7, tables=[dict(thscode=audit.CODE, time=[day], table=fields)])


class Clock(datetime):
    current = datetime(2026, 12, 16, 1, 10, tzinfo=CHINA)

    @classmethod
    def now(cls, tz=None):
        return cls.current


class Session:
    def __init__(self):
        self.calls = []
        self.limit = 100000
        self.renew = False
        self.failure = self.mutate = None

    def post(self, url, **kwargs):
        name = url.split("/")[-1]
        self.calls.append(name)
        if name == "get_data_volume":
            if self.renew:
                self.renew = False
                raise ServiceError("authentication")
            stat = dict(limit=self.limit, usage=0)
            data = dict(errorcode=0, tables=dict(BasicDataStat=stat, QuotesDataStat=stat))
        elif name == "get_access_token":
            data = dict(errorcode=0, data=dict(access_token="refreshed-synthetic"))
        elif name == "history_data":
            body = kwargs["json"]
            day = body["reqBody"]["startdate"]
            if body != audit.query(day) or day in audit.ALREADY_TRIED:
                raise AssertionError("unexpected outgoing payload")
            if self.failure:
                raise ServiceError(*self.failure)
            data = reply(day)
            if self.mutate:
                self.mutate(data)
        else:
            raise AssertionError("unapproved endpoint")
        return SimpleNamespace(status_code=200, json=lambda: data)

    def close(self):
        pass


class PriceReview(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"QUANT_DATA_ROOT": root, "ifind_api_access_token": "synthetic-access",
                                                   "ifind_api_refresh_token": "synthetic-refresh"}))
        self.s = load_settings()
        self.fake = Session()
        self.build = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session", return_value=self.fake))
        for module in ("ths_price_review_run", "ths_index_job", "ths_history_budget"):
            stack.enter_context(patch("quant_core." + module + ".datetime", Clock))
        self.gate = dict(day="2026-12-15", ready=True, pending=[])
        stack.enter_context(patch.object(job.history, "admission", return_value=self.gate))
        stack.enter_context(patch.object(job.history, "_reserves", return_value=dict(market=300)))
        self.original = {d: dict(values=BEFORE.copy(), receipt_id="a" * 64, attempts=[dict(single_day=False)])
                         for d in audit.DAYS}
        self.source = stack.enter_context(patch.object(audit, "source", return_value=self.original))

    def execute(self, day=DAY, digest=None):
        pinned = digest or job.run(self.s)["plan_sha256"]
        return job.run(self.s, write=True, day=day, plan_sha256=pinned)

    def test_restricted_plan_offline_and_stale_or_wrong_day_never_sends(self):
        plan = job.run(self.s)
        self.assertEqual(len(plan["pending"]), 8)
        self.assertEqual(plan["selected"], DAY)
        self.assertEqual(plan["upper_bound"]["market_cells"], 7)
        self.assertEqual(set(plan["excluded"]), set(audit.ALREADY_TRIED))
        self.assertFalse(self.s.warehouse.exists())
        self.assertEqual(self.execute(audit.DAYS[1])["reason"], "pilot_day_required")
        self.assertEqual(self.execute(audit.DAYS[-1])["reason"], "single_day_already_requested")
        self.original[DAY]["receipt_id"] = "c" * 64
        self.assertEqual(self.execute(digest=plan["plan_sha256"])["reason"], "stale_price_plan")
        self.original[DAY]["attempts"].append(dict(single_day=True))
        self.assertEqual(self.execute()["reason"], "single_day_already_requested")
        self.build.assert_not_called()

    def test_quota_and_scheduled_time_and_lock_stop_before_business(self):
        self.gate.update(ready=False, day=None)
        self.assertEqual(self.execute()["reason"], "daily_pending")
        self.gate.update(ready=True, day="2026-12-15")
        with patch.object(Clock, "current", datetime(2026, 12, 15, 22, 22, tzinfo=CHINA)):
            self.assertEqual(self.execute()["reason"], "scheduled_update_due")
        with exclusive_file_lock(self.s.state / store.KIND / "quote_batch.lock"), self.assertRaises(RuntimeError):
            self.execute()
        self.build.assert_not_called()
        self.fake.limit = 100
        self.assertEqual(self.execute()["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.assertFalse(audit.attempt(self.s, DAY).exists())

    def test_single_success_replay_budget_and_second_day_requires_new_plan(self):
        original = job.run(self.s)
        self.fake.renew = True
        result = self.execute()
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["budget"]["http_calls"], 4)
        self.assertEqual(result["budget"]["last_preflight"]["market"]["reserve"], 20300)
        self.assertEqual(result["budget"]["charged_or_reserved"]["market"], 7)
        self.assertEqual(result["decision"]["differences"]["open"], dict(before=None, after=101))
        self.assertFalse(result["research_ready"])
        self.assertFalse(result["replaces_partition"])
        self.assertNotIn("synthetic", json.dumps(result))
        verified = job.verify(self.s, result["receipt"]["sha256"])
        self.assertTrue(verified["verified"])
        self.assertEqual(self.execute()["reason"], "single_day_already_requested")
        self.assertEqual(self.execute(audit.DAYS[1], original["plan_sha256"])["reason"], "stale_price_plan")
        self.assertEqual(self.fake.calls, ["get_data_volume", "get_access_token", "get_data_volume", "history_data"])
        self.assertEqual(self.execute(audit.DAYS[1])["status"], "candidate")
        self.assertTrue(job.verify(self.s, result["receipt"]["sha256"])["verified"])
        self.assertFalse(store.catalogue_path(self.s).exists())
        self.assertFalse(self.s.raw.exists())
        self.assertFalse(self.s.core.exists())

    def test_no_improvement_stops_expansion_and_preserves_empty_reply(self):
        self.fake.mutate = lambda d: d.update(tables=[], dataVol=0)
        out = self.execute()
        self.assertEqual(out["decision"]["status"], "empty_response")
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(self.execute(audit.DAYS[1])["reason"], "no_confirmed_price_improvement")
        self.assertTrue(job.verify(self.s, out["receipt"]["sha256"])["verified"])
        self.assertEqual(self.fake.calls.count("history_data"), 1)

    def test_no_retry_on_expired_business_authentication(self):
        self.fake.failure = ("authentication", 401)
        out = self.execute()
        self.assertEqual(out["decision"]["status"], "provider_failure")
        self.assertEqual(out["budget"]["unknown_billing_calls"], 1)
        self.assertEqual(out["budget"]["charged_or_reserved"]["market"], 7)
        self.assertEqual(self.execute()["reason"], "single_day_already_requested")
        self.assertEqual(self.fake.calls, ["get_data_volume", "history_data"])

    def test_attempt_without_confirmation_blocks_every_day(self):
        folder = audit.attempt(self.s, DAY)
        folder.mkdir(parents=True)
        (folder / "attempt.json").write_text("{}")
        self.assertEqual(self.execute(audit.DAYS[1])["reason"], "unconfirmed_attempt")
        self.build.assert_not_called()

    def test_excess_charge_and_tampered_evidence_are_not_cache_misses(self):
        self.fake.mutate = lambda d: d.update(dataVol=8)
        out = self.execute()
        self.assertTrue(out["budget"]["upper_bound_exceeded"])
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(self.execute(audit.DAYS[1])["reason"], "no_confirmed_price_improvement")
        PublicationReader(self.s).file(out["reply"]).write_text("{}")
        with self.assertRaises(ValueError):
            self.execute()
        with self.assertRaises(ValueError):
            job.verify(self.s, out["receipt"]["sha256"])
        self.assertEqual(self.fake.calls.count("history_data"), 1)

    def test_invalid_data_disagreement_and_only_two_prices_are_all_held(self):
        for case in ("other_code", "wrong_day", "duplicate", "range", "nan", "unit", "conflict", "missing",
                     "volume", "billing", "metadata"):
            response = reply()
            t = response["tables"][0]
            fields = t["table"]
            if case == "other_code":
                t.update(thscode="885001.TI")
            if case == "wrong_day":
                t.update(time=[audit.DAYS[1]])
            if case == "duplicate":
                response["tables"].append(t)
            if case == "range":
                fields["high"] = [99]
            if case == "nan":
                fields["open"] = [float("nan")]
            if case == "unit":
                response["datatype"] = [dict(itemid=k, unit="手" if k == "volume" else "") for k in fields]
            if case == "conflict":
                fields["close"] = [101]
            if case == "missing":
                fields.update(open=[None], high=[None], low=[None], volume=[None], amt=[None])
                response.update(dataVol=2)
            if case == "volume":
                fields.update(volume=[0])
            if case == "billing":
                response.pop("dataVol")
            if case == "metadata":
                response["datatype"] = []
            with self.subTest(case=case):
                result = audit._result(DAY, BEFORE, dict(payload=response))
                self.assertNotEqual(result["status"], "complete_price_candidate")
                if case == "conflict":
                    self.assertEqual(result["differences"]["close"]["after"], 101)
                if case == "missing":
                    self.assertEqual(result["status"], "price_still_missing")

    real_source = staticmethod(audit.source)

    def test_real_parquet_and_undelivered_raw_single_day_also_block_duplicates(self):
        days = sorted(audit.DAYS)
        fields = {("amt" if k == "amount" else k): [v] * len(days) for k, v in BEFORE.items()}
        response = dict(errorcode=0, dataVol=20, tables=[dict(thscode=audit.CODE, time=days, table=fields)])
        params = dict(codes=[audit.CODE], start=days[0], end=days[-1])
        rid = store.save_raw(self.s, "quotes", params, response, days[-1])
        rows = [dict(trade_date=d, index_code=audit.CODE, all_fields=False, **BEFORE) for d in days]
        store.save_partition(self.s, "quotes", "whole", rid, rows, store.QUOTE_COLUMNS)
        late = store.save_raw(self.s, "quotes", dict(params, start=DAY, end=DAY),
                              dict(errorcode=-4001, tables=[]), DAY)
        life = {audit.CODE: dict(start_date="2011-07-01", end_date=None)}
        with patch.object(job.job, "trading_days", return_value=days), patch.object(job.job, "_universe", return_value=life):
            source = self.real_source(self.s)
            self.assertEqual(source[DAY]["values"], BEFORE)
            self.assertIn(late, {x["receipt_id"] for x in source[DAY]["attempts"] if not x["registered"]})
            self.assertEqual(audit._reason(DAY, source[DAY]), "single_day_already_requested")
            store.raw_path(self.s, rid).write_bytes(b"bad")
            with self.assertRaises(OSError):
                self.real_source(self.s)
        self.build.assert_not_called()

    def test_cli_write_is_exact_and_verify_is_read_only(self):
        script = Path(__file__).resolve().parents[1] / "scripts/ths_price_review.py"
        for args in (["run"], ["run", "--write"], ["plan", "--write"], ["verify", "--write"],
                     ["run", "--wri", "--day", DAY, "--plan-sha256", "b" * 64]):
            result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
