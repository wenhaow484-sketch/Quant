"""全部使用合成行情/Mock SDK；通过不代表真实PandaData或策略有效。"""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.data_sources.pandadata import Credentials, PandaDataClient, classify_error, scrub
from quant_core.data_quality.checks import (Findings, check_daily, check_pool, check_st_events,
    check_suspensions, check_table, classify_daily_presence, compare_fact, reconstruct_st)
from quant_core.data_quality.pandadata_audit import call_plan, error_recovered, run_audit


def daily(code="002411.SZ", day="2023-07-11", volume=100):
    return pd.DataFrame([dict(stock_code=code, trade_date=day, open=1., high=1.1, low=.9, close=1., volume=volume, amount=100.)])


class HistoricalChecksTests(unittest.TestCase):
    def test_normalized_duplicates_and_bad_fields_keep_evidence(self):
        frame = pd.concat([daily(), daily()], ignore_index=True)
        frame.loc[1, "stock_code"] = " 002411.sz "
        frame.loc[1, "trade_date"] = "20230711"
        book = check_table(frame, required=frame.columns, keys=("stock_code", "trade_date"), dates=("trade_date",))
        self.assertTrue(any(r["check"] == "duplicate_keys" and r["count"] == 2 for r in book.summary))
        self.assertEqual(len(frame), 2)
        self.assertTrue(book.details)

    def test_null_invalid_date_code_and_numeric(self):
        frame = daily()
        frame.loc[0, "stock_code"] = "not-a-code"
        frame.loc[0, "trade_date"] = "20230230"
        frame.loc[0, "close"] = float("inf")
        frame.loc[0, "amount"] = None
        book = check_daily(frame, dataset="bad", start="2023-01-01", end="2023-12-31")
        checks = {r["check"]: r["status"] for r in book.summary}
        for check in ("code_format", "date_format:trade_date", "nonfinite_numeric", "null:amount"):
            self.assertEqual(checks[check], "FAIL")

    def test_lifetime_edges_and_query_leakage(self):
        frame = pd.concat([daily(day="2023-07-10"), daily(day="2023-07-11"), daily(day="2023-07-12")], ignore_index=True)
        book = check_daily(frame, dataset="life", start="2023-07-11", end="2023-07-11",
                           lifetimes={"002411.SZ": {"list_date": "2023-07-11", "delist_date": "2023-07-12"}})
        checks = {r["check"]: r for r in book.summary}
        self.assertEqual(checks["before_listing"]["count"], 1)
        self.assertEqual(checks["on_or_after_delisting"]["count"], 1)
        self.assertEqual(checks["outside_query_range"]["count"], 2)

    def test_st_known_history_no_lookahead_and_explicit_removal(self):
        events = pd.DataFrame([
            dict(stock_code="002411.SZ", announcement_date="2020-12-30", effective_date="2020-12-31", status="ST"),
            dict(stock_code="002411.SZ", announcement_date="2021-01-03", effective_date="2021-01-02", status="NORMAL")])
        result = reconstruct_st(events, "002411.SZ", ["2020-12-29", "2021-01-01", "2021-01-03", "2021-01-04"])
        self.assertEqual(result.st_state.tolist(), ["unknown", "ST", "ST", "NORMAL"])
        book = check_st_events(events)
        self.assertTrue(any(r["check"] == "st_announcement_after_effective" and r["status"] == "FAIL" for r in book.summary))

    def test_st_end_does_not_imply_normal_and_conflicts_unknown(self):
        events = pd.DataFrame([dict(stock_code="002411.SZ", announcement_date="2020-12-30", effective_date="2020-12-31", status="ST", end_date="2021-01-02")])
        self.assertEqual(reconstruct_st(events, "002411.SZ", ["2021-01-02"]).st_state.iloc[0], "unknown")
        conflict = events.copy()
        conflict["status"] = "*ST"
        self.assertEqual(reconstruct_st(pd.concat([events, conflict]), "002411.SZ", ["2021-01-01"]).st_state.iloc[0], "unknown")

    def test_missing_bar_is_never_suspension_without_evidence(self):
        intervals = [dict(stock_code="002411.SZ", start_date="2023-07-10", resume_date="2023-07-11")]
        dates = ["2023-07-09", "2023-07-10", "2023-07-11", "2023-07-12"]
        result = classify_daily_presence(dates, daily(), "002411.SZ", trading_days=dates[1:], suspensions=intervals)
        self.assertEqual(result.classification.tolist(), ["non_trading_day", "documented_suspension", "bar_present", "missing_unexplained"])
        book = check_suspensions(daily(day="2023-07-10"), intervals)
        self.assertTrue(any(r["check"] == "positive_volume_during_suspension" and r["status"] == "FAIL" for r in book.summary))

    def test_pool_unknown_semantics_not_assumed_listed(self):
        pool = pd.DataFrame({"stock_code": ["000001.SZ"]})
        detail = pd.DataFrame([dict(stock_code="002411.SZ", list_date="2010-05-25", delist_date="2023-07-12")])
        book = check_pool(pool, detail, date="2023-05-04")
        self.assertEqual([r for r in book.summary if r["check"] == "pool_sample_membership"][0]["status"], "UNVERIFIED")
        book = check_pool(pool, detail, date="2023-05-04", semantics="listed")
        self.assertEqual([r for r in book.summary if r["check"] == "pool_sample_membership"][0]["status"], "FAIL")

    def test_unknown_fact_is_not_fail_or_pass(self):
        fact = dict(id="x", expected="2023-07-12", stock_code="002411.SZ", description="摘牌", source_url="https://example.test")
        self.assertEqual(compare_fact(fact, None, Findings()), "UNVERIFIED")
        self.assertEqual(compare_fact(fact, "2023-07-11", Findings()), "FAIL")
        self.assertEqual(compare_fact(fact, "2023-07-12", Findings()), "PASS")


class AdapterTests(unittest.TestCase):
    def test_existing_sdk_cache_is_not_touched(self):
        client = PandaDataClient()
        import panda_data.auth_manager as auth
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "user.json"
            path.write_text("existing synthetic cache", encoding="utf-8")
            with patch.object(auth, "_get_user_json_path", return_value=str(path)), patch.object(client.sdk, "init_token") as login:
                result = client.authenticate(Credentials("u", "p", "https://example.test"))
                self.assertEqual(result["category"], "existing_sdk_cache_requires_review")
                login.assert_not_called()
            self.assertEqual(path.read_text(encoding="utf-8"), "existing synthetic cache")

    def test_error_categories_and_no_exception_message_persisted(self):
        class Error(Exception):
            def __init__(self, code):
                super().__init__("private-password")
                self.code = code
        for code, expected in [(200005, "authentication"), (200103, "permission"), (100006, "invalid_request"), (500001, "rate_limit"), (600001, "interface_exception")]:
            result = classify_error(Error(code))
            self.assertEqual(result["category"], expected)
            self.assertNotIn("private-password", json.dumps(result))
        self.assertEqual(classify_error(Exception("[错误码 200103 : xxx]"))["category"], "permission")

    def test_credentials_repr_and_recursive_scrub(self):
        secret = "my-private-password"
        self.assertNotIn(secret, repr(Credentials("user", secret)))
        value = scrub({"password": secret, "nested": ["prefix" + secret]}, [secret])
        self.assertNotIn(secret, json.dumps(value))

    def test_auth_uses_memory_and_bounded_timeout(self):
        # 真实SDK离线导入，登录函数全部Mock，不接触网络或磁盘认证缓存。
        client = PandaDataClient()
        import panda_data.auth_manager as auth
        def login(**kw):
            auth._persist_credentials("u", "p", "url", 1)
            print("fake-secret-token")
            return "fake-secret-token"
        with patch.object(client.sdk, "init_token", side_effect=login), patch.object(client.sdk, "init"), patch.object(client.sdk, "is_authenticated", return_value=True), patch.object(auth, "_persist_credentials") as persist:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = client.authenticate(Credentials("u", "p", "https://example.test"))
            self.assertEqual(result["status"], "PASS")
            persist.assert_not_called()
            self.assertNotIn("fake-secret", out.getvalue())


class FakeClient:
    probe = {"status": "PASS", "sdk_version": "synthetic", "signatures": {}}
    secrets = ["fake-secret-password"]
    def authenticate(self, credentials):
        return {"status": "PASS", "category": "synthetic", "remote_attempted": False}
    def call(self, method, params):
        record = dict(method=method, params=params, status="PASS", category="synthetic", remote_attempted=False)
        if method == "get_stock_daily" and params["symbol"] == ["002411.SZ"]:
            return None, record | dict(status="ERROR", category="permission")
        if method == "get_stock_daily":
            frame = daily("000001.SZ", "2023-07-11").rename(columns={"stock_code": "symbol", "trade_date": "date"})
            frame["token"] = "unrecognized-secret"
            return frame, record | {"rows": len(frame)}
        if method == "get_trade_cal":
            return pd.DataFrame({"nature_date": ["20230711"], "is_trade": [1]}), record
        return pd.DataFrame(), record


class ReportingTests(unittest.TestCase):
    def test_multi_date_retry_requires_all_dates_to_recover(self):
        old = {"id": "pool", "method": "get_trade_list", "params": {"date": ["20230103", "20230104"]}, "status": "ERROR"}
        retry = {"retry_of": "pool", "status": "PASS", "params": {"date": "20230103"}}
        self.assertFalse(error_recovered(old, [old, retry]))
        self.assertTrue(error_recovered(old, [old, retry, retry | {"params": {"date": "20230104"}}]))

    def test_bounded_plan_no_empty_symbols_or_future_dates(self):
        plan = call_plan("2021-01-01", "2023-07-12")
        for _, method, params in plan:
            if method == "get_stock_daily":
                self.assertIn(params["symbol"], [["002411.SZ"], ["000001.SZ"]])
                self.assertTrue(params["st"])
        with self.assertRaises(ValueError):
            call_plan("2020-01-01", "2021-01-01")

    def test_partial_failure_report_unique_runs_and_replay_hashes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"QUANT_DATA_ROOT": tmp}), patch("quant_core.data_quality.pandadata_audit.load_credentials", return_value=Credentials()):
            kwargs = dict(live=True, write=True, start="2023-07-11", end="2023-07-11", client=FakeClient(), progress=lambda *a, **k: None)
            first = run_audit(**kwargs)
            second = run_audit(**kwargs)
            self.assertNotEqual(first["report_dir"], second["report_dir"])
            root = Path(first["report_dir"])
            manifest = json.loads((root / "audit_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(first["api_errors"], 1)
            self.assertTrue((root / "audit_report.md").exists())
            self.assertTrue(any(c["status"] == "PASS" for c in manifest["calls"]))
            for path in root.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="utf-8-sig")
                    self.assertNotIn("fake-secret-password", text)
                    self.assertNotIn("unrecognized-secret", text)
            replay = run_audit(write=True, replay=root, start="2023-07-11", end="2023-07-11", client=FakeClient())
            replay_manifest = json.loads((Path(replay["report_dir"]) / "audit_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(all(not c["remote_attempted"] for c in replay_manifest["calls"]))
            raw = root / "raw" / "detail_current.json"
            raw.write_text("{}", encoding="utf-8")
            bad = run_audit(write=True, replay=root, start="2023-07-11", end="2023-07-11", client=FakeClient())
            self.assertGreater(bad["checks"].get("ERROR", 0), 0)

    def test_dry_run_from_other_directory_and_credential_only_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "local.toml"
            config.write_text("[pandadata]\nusername='fake'\npassword='fake'\n", encoding="utf-8")
            env = dict(os.environ, QUANT_CONFIG=str(config), QUANT_DATA_ROOT=str(Path(tmp) / "absent"))
            result = subprocess.run([sys.executable, "-X", "utf8", str(PROJECT_ROOT / "scripts/data_audit/audit_pandadata.py")],
                                    cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["dry_run"])
            self.assertFalse((Path(tmp) / "absent").exists())


if __name__ == "__main__":
    unittest.main()
