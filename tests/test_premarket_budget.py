"""No remote traffic. The account examples use only a synthetic four-transfer ledger."""

from dataclasses import replace
from datetime import timedelta
import os
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from quant_core import (
    premarket_budget as budget,
    premarket_cycle_receipt as journal,
    premarket_state as state,
)
from quant_core.config import load_settings
from quant_core.infra.publication import write_object
from quant_core.premarket_state_capture import _OneShotControl
from quant_core.provider import ProviderError
from quant_core.request_control import RequestController
from test_premarket_state import DAY, NOW


class SmallRequestTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"QUANT_DATA_ROOT": tmp}))
        self.s = load_settings()
        self.ctl = _OneShotControl(self.s, DAY, lambda: NOW)
        self.ctl.clock = lambda: NOW.timestamp()

    def read(self):
        return budget.check(self.s, DAY, NOW, budget.spec(self.ctl.policy))

    def add(self, allocation, module="stock_minute", finished=True, age=700, attempt="test"):
        with self.ctl._connection() as db:
            db.execute(
                "insert into network_attempts values(?,?,?,'business',10,?,?,?,null)",
                [attempt, NOW.timestamp() - age, DAY, allocation if finished else 0, allocation, finished],
            )
            db.execute("insert into network_modules values (?,?)", [attempt, module])

    def test_no_file_creation_and_smaller_config_preserved(self):
        self.assertTrue(self.read()["permitted"])
        self.assertFalse(self.s.state.exists())
        small = replace(self.ctl.policy, response_cap_bytes=1000)
        with patch.object(budget, "load_request_policy", return_value=small):
            self.assertEqual(self.read()["reason"], "premarket_quota_policy_changed")
            self.assertEqual(_OneShotControl(self.s, DAY, lambda: NOW).policy.response_cap_bytes, 1000)

    def test_initialized_empty_ledger_uses_zero_counts(self):
        with self.ctl._connection():
            pass
        self.assertTrue(self.read()["permitted"])
        with patch.object(budget, "_read", return_value=((0, None, 0, 0, 0, 0), (0, 0, 0))):
            self.assertEqual(self.read()["reason"], "premarket_quota_unavailable")

    def test_minute_cannot_send_but_smaller_calls_can_fit(self):
        self.add(4550 * 1024**2)
        old = RequestController(
            self.s, clock=lambda: NOW.timestamp(), admission_until=state.clock.cutoff(DAY).timestamp()
        )
        self.assertFalse(old.market_request_fits_today("stock_minute"))
        self.assertTrue(self.read()["permitted"])
        self.assertEqual(self.read()["required_account_bytes"], 4 * (4 * 1024**2 + 1))
        for method in ("authentication", *state.METHODS):
            if method != "authentication":
                self.ctl.arm(method)
            identifier = self.ctl.acquire(10, "business" if method != "authentication" else method)
            self.ctl.finish(identifier, budget.MAX_RESPONSE)
            self.ctl.clock = lambda n=self.ctl.clock(): n + 1
        with self.ctl._connection() as db:
            used = db.execute("select sum(response_bytes) from network_attempts").fetchone()[0]
        self.assertGreaterEqual(self.ctl.account_policy.daily_budget_bytes - used, budget.CLOSE_RESERVE)

    def test_hold_all_outstanding_transfers_and_exact_boundary(self):
        needed = self.read()["required_account_bytes"]
        self.add(self.ctl.account_policy.daily_budget_bytes - budget.CLOSE_RESERVE - needed, finished=False)
        self.assertTrue(self.read()["permitted"])
        self.add(1, attempt="second")
        self.assertEqual(self.read()["reason"], "premarket_account_hold")

    def test_optional_account_and_other_rate_controls(self):
        with self.ctl._connection() as db:
            self.ctl._put(db, "cooldown_until", NOW.timestamp() + 5)
        self.assertEqual(self.read()["reason"], "premarket_cooldown")
        with self.ctl._connection() as db:
            self.ctl._put(db, "cooldown_until", 0)
            self.ctl._put(db, "account_day_blocked_until", NOW.timestamp() + 5)
        self.assertEqual(self.read()["reason"], "premarket_account_hold")
        with self.ctl._connection() as db:
            self.ctl._put(db, "account_day_blocked_until", 0)
            db.execute(
                """insert into network_attempts select 't'||i,?,?,'authentication',0,10,10,true,null
                         from range(237) t(i)""",
                [NOW.timestamp() - 1, DAY],
            )
        self.assertEqual(self.read()["reason"], "premarket_rate_hold")
        with patch.object(budget, "_read", return_value=((0, 0, 0, 0, 297, 0), (0, 0, 0))):
            self.assertEqual(self.read()["reason"], "premarket_rate_hold")

    def test_separate_other_budget_and_unavailable(self):
        self.add(1960000000, module="other")
        self.assertEqual(self.read()["reason"], "premarket_module_hold")
        with patch.object(budget, "_read", side_effect=OSError("not for report")):
            state_ = self.read()
            self.assertEqual(state_["reason"], "premarket_quota_unavailable")
            self.assertNotIn("not for report", str(state_))

    def test_oversize_body_and_other_module_never_acquire(self):
        for n, module in ((budget.MAX_REQUEST + 1, "other"), (5, "stock_minute"), (True, "other")):
            with self.assertRaises(ProviderError):
                self.ctl.acquire(n, "authentication", module)
        self.assertFalse(self.s.state.exists())


class CycleEvidenceTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"QUANT_DATA_ROOT": tmp}))
        self.s = load_settings()
        self.notice = write_object(self.s, self.s.reports / "notices", dict(orders=[]))
        self.out = dict(
            receipt=self.notice, sent=False, capture_reason="premarket_account_hold", on_time=True
        )

    def test_no_login_reason_and_previous_notice_are_bound(self):
        one = journal.record(self.s, NOW, self.out, lambda: NOW)
        self.assertEqual(
            journal.latest(self.s, DAY, self.notice, NOW)["capture_reason"], "premarket_account_hold"
        )
        two = journal.record(
            self.s, NOW, self.out | dict(capture_reason="unexpected private data"), lambda: NOW
        )
        self.assertNotEqual(one["cycle_receipt"], two["cycle_receipt"])
        self.assertTrue((self.s.warehouse / one["cycle_receipt"]["path"]).is_file())
        result = journal.latest(self.s, DAY, None, NOW)
        self.assertEqual(result["capture_reason"], "capture_unverified")
        self.assertFalse(result["notice_matches"])
        self.assertFalse(result["executable"])
        self.assertIsNone(journal.latest(self.s, "2026-12-17", self.notice, NOW))
        self.assertFalse(
            journal.latest(self.s, DAY, self.notice, NOW - timedelta(seconds=1))["finished_before_cutoff"]
        )

    def test_corrupt_receipt_and_slow_publish(self):
        times = iter((NOW, state.clock.cutoff(DAY)))
        out = journal.record(self.s, NOW, self.out, lambda: next(times))
        self.assertFalse(out["on_time"])
        (self.s.warehouse / out["cycle_receipt"]["path"]).write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            journal.latest(self.s, DAY, self.notice, NOW)
