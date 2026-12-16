"""只用合成 Raw 和隔离账本，不调用 SDK。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import label_witness as task, label_witness_fetch as fetch
from quant_core.config import load_settings
from quant_core.infra.database import catalog_connection
from quant_core.locking import exclusive_file_lock
from quant_core.provider import ProviderError
from quant_core.request_control import BILLING_TIMEZONE, RequestControlError


class FakeProvider:
    def __init__(self, settings):
        self.meta = {}
        self.sensitive_values = ()
        self.calls = []
        self.fail = False

    def __enter__(self):
        key = self._control.acquire(1, "authentication", "other")
        self._control.finish(key, 1)
        return self

    def __exit__(self, *_):
        pass

    def fetch(self, method, params):
        identifier = self._control.acquire(100, "business", "stock_daily")
        self.calls.append(params["symbol"])
        self._control.finish(identifier, 20)
        if self.fail:
            raise ProviderError("network_or_timeout")
        return pd.DataFrame(
            [
                dict(symbol=code, date="20261009", open=1.0, close=2.0, high=2.0, low=1.0)
                for code in params["symbol"]
            ]
        )


class WitnessFetchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        config = base / "test.toml"
        config.write_text("[paths]\ndata_root=" + json.dumps((base / "data").as_posix()), encoding="utf-8")
        self.settings = load_settings(config)
        requests = task.requests_for(["000001.SZ"]) | task.requests_for(["000002.SZ"])
        self.plan = dict(id="test", requests=requests, baseline={}, missing={})
        self.saved = dict(published_at="2020-01-01T00:00:00+00:00")
        self.provider = FakeProvider(self.settings)

    def run_fetch(self, **kwargs):
        with (
            patch.object(fetch, "ForwardProvider", return_value=self.provider),
            patch.object(fetch, "_admission", return_value=time.time() + 120),
            patch.object(fetch, "scope", return_value=(self.saved, None, self.plan)),
        ):
            return fetch.fetch_witness(self.settings, write=True, **kwargs)

    def test_fixed_requests_cover_only_supplied_codes(self):
        codes = [f"{i:06d}.SZ" for i in range(300001, 305220)]
        requests = task.requests_for(codes)
        self.assertEqual(len(requests), 14)
        self.assertEqual([c for p in requests.values() for c in p["symbol"]], codes)
        self.assertTrue(
            all(
                len(p["symbol"]) <= 400 and p["start_date"] == "20261009" and p["end_date"] == "20261127"
                for p in requests.values()
            )
        )
        with self.assertRaises(ValueError):
            task.requests_for(codes + ["600123.SH"])

    def test_without_write_or_invalid_cap_no_job_is_created(self):
        with self.assertRaises(ValueError):
            fetch.fetch_witness(self.settings)
        for cap in [0, 15, True]:
            with self.assertRaises(ValueError):
                self.run_fetch(max_calls=cap)
        self.assertFalse(self.settings.state.exists())

    def test_partial_success_and_restarts_use_distinct_ledger_and_no_repeat(self):
        self.assertEqual(self.run_fetch()["received"], 1)
        after = self.run_fetch()
        self.assertTrue(after["ready_for_build"])
        self.assertEqual(self.run_fetch()["calls_this_run"], 0)
        self.assertEqual(self.provider.calls, [["000001.SZ"], ["000002.SZ"]])
        self.assertFalse((self.settings.state / "forward_receipts_v1.duckdb").exists())
        self.assertEqual(after["requests_remaining"], {"business": 14, "authentication": 14})
        with catalog_connection(self.settings.state / "api_control.duckdb", read_only=True) as con:
            actual = con.execute(
                "SELECT count(*),max(reserved_bytes) FROM network_attempts WHERE finished"
            ).fetchone()
            self.assertEqual(actual, (4, task.CAP + 1))

    def test_uncertain_request_needs_explicit_retry_and_stops_after_two(self):
        self.plan["requests"].popitem()
        self.provider.fail = True
        self.assertEqual(self.run_fetch()["stopped"], "network_or_timeout")
        self.assertEqual(self.run_fetch()["calls_this_run"], 0)
        self.assertEqual(self.run_fetch(retry_failed=True)["calls_this_run"], 1)
        self.assertEqual(self.run_fetch(retry_failed=True)["calls_this_run"], 0)
        self.assertEqual(len(self.provider.calls), 2)

    def test_no_transfer_during_close_or_after_deadline(self):
        with self.assertRaises(ProviderError):
            fetch._admission(datetime(2026, 12, 16, 15, tzinfo=BILLING_TIMEZONE))
        with exclusive_file_lock(self.settings.state / "after_close.lock"):
            self.assertEqual(self.run_fetch()["stopped"], "closing_job_active")
        self.assertFalse(self.provider.calls)
        with patch.object(fetch, "_admission", return_value=time.time() - 1):
            control = fetch.WitnessController(self.settings, self.plan, [], 1)
            with self.assertRaises(RequestControlError):
                control.acquire(2, "authentication")

    def test_account_reserve_and_total_retry_limit(self):
        with patch.object(fetch, "_admission", return_value=time.time() + 60):
            control = fetch.WitnessController(self.settings, self.plan, [], 1)
        control.account_policy = replace(control.account_policy, daily_budget_bytes=512 * 1024**2 + task.CAP)
        self.assertFalse(control.market_request_fits_today("stock_daily"))
        control.account_policy = replace(
            control.account_policy, daily_budget_bytes=512 * 1024**2 + task.CAP + 1
        )
        self.assertTrue(control.market_request_fits_today("stock_daily"))
        control.records = [dict(kind="authentication")] * 16
        with self.assertRaises(RequestControlError):
            control.acquire(1, "authentication")

    def test_corrupt_or_orphan_receipt_is_never_replaced(self):
        self.run_fetch()
        raw = task.isolated(self.settings).raw
        path = next(raw.rglob("manifest.json"))
        path.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.run_fetch()
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(path.read_bytes(), b"bad")
