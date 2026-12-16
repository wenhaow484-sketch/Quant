from contextlib import ExitStack
from copy import deepcopy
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

from quant_core import minute_crosscheck as check, minute_crosscheck_run as job
from quant_core.ifind_auction_job import CHINA, ServiceError
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader, write_object

CODE = "000001.SZ"
DAY = "2020-09-18"
DAILY = dict(open=10, high=12, low=9, close=11, volume=1000, amt=12000)


class Clock(datetime):
    current = datetime(2026, 12, 16, 1, 10, tzinfo=CHINA)

    @classmethod
    def now(cls, tz=None):
        return cls.current


def item(day=DAY, category="leading_empty_quotes"):
    prices = {name: DAILY[name] for name in check.PRICE}
    ordinary = dict(original_ohlc=prices | dict(open=9), daily_ohlc=prices, traded_ohlc=prices,
                    sum_vol=1000, sum_amt=12000, sum_trades=50)
    return dict(trade_date=day, stock_code=CODE, security_id="stable", category=category,
                daily_shares=1000, daily_cny=12000, reasons=[] if category == "leading_empty_quotes" else ["gap"],
                adjustments=dict(plain=ordinary, post=dict(sum_trades=50)))


def payload(ep, day=DAY):
    fields = DAILY if ep == check.MARKET else {check.traded.COUNT: 50}
    row = dict(thscode=CODE, table={k: [v] for k, v in fields.items()})
    if ep == check.MARKET:
        row["time"] = [day]
    return dict(errorcode=0, tables=[row], dataVol=len(fields))


class FakeSession:
    def __init__(self):
        self.calls = []
        self.limit = 100000
        self.fail = self.mutate = None
        self.expired = False

    def post(self, url, **kwargs):
        endpoint = url.split("/")[-1]
        self.calls.append(endpoint)
        if self.fail == endpoint:
            raise ServiceError("network")
        if endpoint == "get_data_volume":
            if self.expired:
                self.expired = False
                raise ServiceError("authentication")
            stat = dict(limit=self.limit, usage=0)
            data = dict(errorcode=0, tables=dict(BasicDataStat=stat, QuotesDataStat=stat))
        elif endpoint == "get_access_token":
            data = dict(errorcode=0, data=dict(access_token="rotated-synthetic"))
        else:
            body = kwargs["json"]
            day = (body["reqBody"]["startdate"] if endpoint == check.MARKET
                   else body["indipara"][0]["indiparams"][0])
            data = payload(endpoint, day)
            if self.mutate:
                self.mutate(data)
        return SimpleNamespace(status_code=200, json=lambda: data)

    def close(self):
        pass


class Crosscheck(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state")
        self.fake = FakeSession()
        stack.enter_context(patch.dict(os.environ, {"ifind_api_access_token": "synthetic-token",
                                                  "ifind_api_refresh_token": "synthetic-refresh"}))
        self.client = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session",
                                                return_value=self.fake))
        for mod in ("minute_crosscheck_run", "ths_history_budget", "ths_index_job"):
            stack.enter_context(patch("quant_core." + mod + ".datetime", Clock))
        self.gate = stack.enter_context(patch.object(job.ths_history, "admission",
             return_value=dict(ready=True, day="2026-12-15", pending=[])))
        stack.enter_context(patch.object(job.ths_history, "_reserves",
                                         return_value=dict(auction=30, basic=100, market=80)))
        stack.enter_context(patch.object(job, "partitions", return_value=[]))
        self.days = [DAY]
        self.load = stack.enter_context(patch.object(check, "load_source", side_effect=self.source))

    def source(self, *args):
        return dict(reader=PublicationReader(self.s), manifest={}, version="f"*64, scope={},
                    report=dict(start="2020-09-01", through=DAY), parts=[], prior={},
                    batches=[[check.request(day, [CODE], ep) for ep in check.ENDPOINTS] for day in self.days],
                    items=[item(day) for day in self.days])

    def execute(self, **kwargs):
        return job.run(self.s, "f"*64, "a"*64, write=True, details=True, **kwargs)

    def test_plan_is_offline_and_detects_new_release_checksum(self):
        out = job.run(self.s, "f"*64, "a"*64)
        self.assertEqual(out["scheduled_upper"], dict(batches=1, days=1, business_calls=2,
                                                   quota_checks=2, http_upper=8, cells=7, basic=1, market=6))
        self.client.assert_not_called()
        self.assertFalse(self.s.reports.exists())
        self.assertFalse(self.s.state.exists())
        self.load.side_effect = None
        path = self.s.reports / check.KIND / "traded_ohlc_v1" / ("f"*64) / "manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        with self.assertRaises(ValueError):
            self.real_load(self.s, "f"*64, "a"*64)

    real_load = staticmethod(check.load_source)

    def test_one_day_first_then_cache_avoids_repeated_quotas_and_business(self):
        self.days.append("2020-09-17")
        first = self.execute(max_days=3)
        self.assertEqual(first["selected_days"], [DAY])
        self.assertEqual(first["actual"]["calls"], 2)
        self.assertEqual(first["actual"]["http_calls"], 4)
        self.assertEqual(first["actual"]["charged_or_reserved"], dict(basic=1, market=6))
        self.assertEqual(first["actual"]["last_preflight"]["basic"]["queued_reserve"], 130)
        self.assertEqual(first["actual"]["last_preflight"]["market"]["queued_reserve"], 80)
        self.assertEqual(first["actual"]["last_preflight"]["basic"]["reserve"], 20130)
        self.assertEqual(first["rows"][0]["decision"], "daily_evidence_only")
        self.assertFalse(first["research_ready"])
        second = self.execute(max_days=3)
        self.assertEqual(second["selected_days"], ["2020-09-17"])
        self.assertEqual(second["summary"]["new_daily_match"], 2)
        self.assertEqual(second["status"], "processed")
        self.assertEqual(self.execute()["summary"], second["summary"])
        self.assertEqual(len(self.fake.calls), 8)
        self.assertNotIn("synthetic-token", json.dumps(second))
        self.assertEqual(PublicationReader(self.s).json(second["receipt"])["rows"], second["rows"])

    def test_interrupted_after_market_resumes_only_count_query(self):
        first = self.execute(max_calls=1)
        self.assertEqual(first["rows"][0]["reasons"], ["awaiting_basic_data_service"])
        self.assertIsNone(first["rows"][0]["daily_count_match"])
        self.assertTrue(first["rows"][0]["traded_ohlc_match"])
        second = self.execute(max_calls=1)
        self.assertEqual(second["actual"]["calls"], 1)
        self.assertEqual(second["summary"]["pending"], 0)
        self.assertEqual(self.fake.calls.count(check.MARKET), 1)
        self.assertEqual(self.fake.calls.count(check.BASIC), 1)

    def test_failed_request_remains_reserved_and_cannot_be_retried(self):
        self.fake.fail = check.MARKET
        report = self.execute()
        self.assertEqual(report["actual"]["unknown_billing_calls"], 1)
        self.assertEqual(report["unconfirmed"][0]["endpoint"], check.MARKET)
        self.assertEqual(report["actual"]["charged_or_reserved"]["market"], 6)
        self.assertEqual(self.execute()["reason"], "unconfirmed_attempt")
        self.assertEqual(self.fake.calls, ["get_data_volume", check.MARKET])

    def test_existing_proof_tamper_is_not_a_cache_miss(self):
        out = self.execute()
        path = PublicationReader(self.s).file(out["rows"][0]["receipts"][check.BASIC])
        path.write_text("{}")
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(len(self.fake.calls), 4)

    def test_refresh_and_quota_included_in_transport_limit(self):
        self.fake.expired = True
        out = self.execute(max_http=4)
        self.assertEqual(self.fake.calls, ["get_data_volume", "get_access_token", "get_data_volume", check.MARKET])
        self.assertEqual(out["actual"]["http_calls"], 4)
        self.assertEqual(out["actual"]["calls"], 1)
        self.assertNotIn("rotated-synthetic", json.dumps(out))

    def test_malformed_billing_and_reserve_do_not_issue_more_requests(self):
        self.fake.limit = 100
        out = self.execute()
        self.assertEqual(out["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.fake.limit = 100000
        self.fake.mutate = lambda d: d.update(dataVol=d["dataVol"] + 1)
        bad = self.execute()
        self.assertTrue(bad["actual"]["upper_bound_exceeded"])
        self.assertNotIn(check.BASIC, self.fake.calls)

    def test_all_admission_limits_checked_before_any_network(self):
        with patch.object(Clock, "current", datetime(2026, 12, 15, 16, 10, tzinfo=CHINA)):
            self.assertEqual(self.execute()["reason"], "before_evening_close")
        for kwargs in [dict(max_cells=5), dict(max_market_cells=5), dict(max_http=3)]:
            self.assertEqual(self.execute(**kwargs)["status"], "blocked")
        for kwargs in [dict(max_seconds=0), dict(max_http=-1), dict(max_calls=161), dict(max_days=81)]:
            with self.assertRaises(ValueError):
                self.execute(**kwargs)
        self.gate.return_value = dict(day=None, pending=["daily"], ready=False)
        self.assertEqual(self.execute()["reason"], "daily_pending")
        with patch.object(job, "update_due", return_value=True):
            self.assertEqual(self.execute()["reason"], "scheduled_update_due")
        with exclusive_file_lock(self.s.state / "after_close.lock"), self.assertRaises(RuntimeError):
            self.execute()
        self.assertFalse(self.fake.calls)

    def test_receipt_rejects_mixed_codes_dates_fields_and_floats(self):
        request = check.request(DAY, [CODE], check.MARKET)
        for kind in ("date", "symbol", "duplicate", "bad_field", "nan", "status", "unit"):
            reply = payload(check.MARKET)
            row = reply["tables"][0]
            if kind == "date":
                row["time"] = ["2020-09-17"]
            elif kind == "symbol":
                row["thscode"] = "600000.SH"
            elif kind == "duplicate":
                reply["tables"].append(deepcopy(row))
            elif kind == "bad_field":
                row["table"]["unexpected"] = [1]
            elif kind == "nan":
                row["table"]["close"] = ["NaN"]
            elif kind == "unit":
                reply["datatype"] = [dict(itemid=k, unit="手" if k == "volume" else "元") for k in DAILY]
            else:
                reply["errorcode"] = -1
            ref = write_object(self.s, self.s.reports, dict(endpoint=check.MARKET, query=request["query"],
                               observed_at="2021-01-01T10:00:00+00:00", result=reply))
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                check._receipt(PublicationReader(self.s), ref, request)

    def test_matching_counts_do_not_override_prices_quantity_or_quarantine(self):
        refs = {check.MARKET: dict(values={CODE: DAILY.copy()}, receipt={}),
                check.BASIC: dict(values={CODE: {check.traded.COUNT: 50}}, receipt={})}
        self.assertEqual(check.compare(item(category="close_difference"), refs)["decision"], "quarantined")
        self.assertEqual(check.compare(item(category="other_gap"), {})["decision"], "minute_gap")
        for key, value in (("close", 11.01), ("volume", 10), ("amt", 12000.51), ("open", None)):
            broken = deepcopy(refs)
            broken[check.MARKET]["values"][CODE][key] = value
            result = check.compare(item(), broken)
            self.assertEqual(result["decision"], "quarantined")
            self.assertTrue(result["daily_count_match"])
            self.assertFalse(result["independent_daily_match"])
        self.assertEqual(check._amount_match(12000, 12000.50, False), "within_half_yuan")
        self.assertIsNone(check._amount_match(12000.01, 12000.02, False))
        self.assertIsNone(check._amount_match(12000, 12000.55, False))
        self.assertEqual(check._amount_match(12000, 12000.55, True), "previous_cumulative_truncation")
        refs[check.BASIC]["values"][CODE][check.traded.COUNT] = 55
        result = check.compare(item(), refs)
        self.assertTrue(result["frozen_ohlc_match"])
        self.assertFalse(result["daily_count_match"])
        self.assertEqual(result["ifind_minus_reference"]["plain_trades"], 5)

    def test_cli_write_uses_complete_flag(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_crosscheck.py"
        for args in (["run"], ["run", "--wri"], ["plan", "--write"]):
            result = subprocess.run([sys.executable, "-B", str(script), *args, "--version", "f"*64,
                                     "--manifest-sha256", "a"*64], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
