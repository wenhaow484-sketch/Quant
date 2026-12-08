from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from quant_core import after_close_priority as priority
from quant_core import workbench_stock_coverage as stock_coverage
from quant_core.request_control import BILLING_TIMEZONE, RequestController, RequestControlError, RequestPolicy


class AfterClosePriorityTests(TestCase):
    def test_four_releases_and_billing_day(self):
        day = "2026-12-02"
        now = datetime(2026, 12, 2, 20, 30, tzinfo=BILLING_TIMEZONE)
        with patch.object(priority.closing_update, "plan", return_value={"dates": [day]}), \
                patch.object(priority, "audit_stock_day", return_value={"status": "complete", "expected": 10,
                    "finance": {"status": "complete", "checked": 10}}) as daily, \
                patch.object(priority, "_minute_ready", return_value=True) as minutes, \
                patch.object(priority, "_auction_ready", return_value=True), \
                patch.object(priority, "_lhb_ready", return_value=True):
            self.assertFalse(priority.history_admission(None, now.replace(minute=29))["ready"])
            minutes.assert_not_called()
            self.assertTrue(priority.history_admission(None, now)["ready"])
            # A confirmed exchange holiday can use the last trading day's publication.
            self.assertTrue(priority.history_admission(None, now.replace(day=5, hour=1))["ready"])
            minutes.return_value = False
            self.assertEqual(priority.history_admission(None, now)["pending"], ["1分钟线"])
            daily.return_value["finance"]["status"] = "incomplete"
            self.assertIn("日线财务估值", priority.history_admission(None, now)["pending"])
        with patch.object(priority.closing_update, "plan", side_effect=ValueError("calendar")):
            self.assertFalse(priority.history_admission(None, now)["ready"])

    def test_finance_gate_compares_every_expected_security_and_explained_nulls(self):
        day = "2026-12-02"
        now = datetime(2026, 12, 2, 21, tzinfo=BILLING_TIMEZONE)
        codes = [f"{number:06d}.SZ" for number in range(1, 11)]
        roster = pd.DataFrame({"stock_code": codes, "is_suspended": False, "identity_warning": False,
                               "trade_market_response": True, "suspended_market_response": True,
                               "in_suspended_list": False, "in_trade_list": True,
                               "trade_evidence_id": "trading-list", "suspension_evidence_id": "suspension-list"})
        rows = pd.DataFrame({"stock_code": codes, "trade_date": pd.Timestamp(day), "identity_warning": False,
                             "raw_batch_id": "quote", "units_verified": True, "trade_status_native": 0,
                             "open": 10, "high": 11, "low": 9, "close": 10, "volume_shares": 100,
                             "amount_cny": 1000, "market_cap_reason": "ok", "market_cap_cny": 1000.,
                             "ep": 0.02, "bp": 0.3, "ep_state": "verified_parent_ttm",
                             "bp_state": "verified_ordinary_book", "finance_checked": True,
                             "finance_check_reason": "version_keys_and_disclosures_checked"})
        # An independently checked disclosure gap can legitimately leave a ratio empty.
        rows.loc[0, ["ep", "ep_state"]] = [float("nan"), "disclosure_clock_or_age"]
        summary = {"securities": 10, "finance_checked": 10, "retry_pending": False}
        release = {"days": {day: {"source": {"sha256": "test-source"}, "summary": summary}}}
        with patch.object(priority.closing_update, "plan", return_value={"dates": [day]}), \
                patch.object(priority.closing_update, "latest", return_value=release), \
                patch.object(stock_coverage, "_closing") as source, \
                patch.object(priority, "_minute_ready", return_value=True), \
                patch.object(priority, "_auction_ready", return_value=True), \
                patch.object(priority, "_lhb_ready", return_value=True):
            def admission(frame):
                source.return_value = roster, frame, set(), "pinned roster"
                return priority.history_admission(None, now)

            accepted = admission(rows)
            self.assertTrue(accepted["ready"])
            self.assertEqual(accepted["finance"]["checked"], 10)
            absent_cap = rows.copy()
            absent_cap.loc[2, ["market_cap_cny", "ep", "bp"]] = float("nan")
            absent_cap.loc[2, "market_cap_reason"] = "absent_after_two_later_checks"
            self.assertTrue(admission(absent_cap)["ready"])
            absent_cap.loc[2, "market_cap_reason"] = "missing"
            self.assertEqual(admission(absent_cap)["finance"]["examples"], [codes[2]])
            one_checked = rows.assign(finance_checked=[True] + [False] * 9)
            for reported in (1, 10):
                with self.subTest(summary_checked=reported):
                    summary["finance_checked"] = reported
                    result = admission(one_checked)
                    self.assertFalse(result["ready"])
                    self.assertEqual(result["pending"], ["日线财务估值"])
                    self.assertEqual(result["finance"]["pending"], 9)
                    self.assertEqual(result["finance"]["examples"], codes[1:])

            for field, wrong in (("stock_code", "600999.SH"), ("trade_date", pd.Timestamp("2026-12-01")),
                                 ("identity_warning", True), ("finance_check_reason", "source_check_pending"),
                                 ("ep_state", "amount_changed_without_version_evidence"), ("ep", float("nan")),
                                 ("market_cap_reason", "missing")):
                with self.subTest(field=field):
                    bad = rows.copy()
                    bad.loc[1, field] = wrong
                    result = admission(bad)
                    self.assertIn("日线财务估值", result["pending"])
                    self.assertIn(codes[1], result["finance"]["examples"])
            self.assertFalse(admission(rows.iloc[:-1])["ready"])
            self.assertFalse(admission(pd.concat([rows.iloc[:-1], rows.iloc[[0]]]))["ready"])
            self.assertFalse(admission(rows.drop(columns="finance_checked"))["ready"])
            summary["retry_pending"] = True
            self.assertFalse(admission(rows)["ready"])

    def test_minute_quality_and_auction_suspend(self):
        with patch.object(priority.minute_catalog, "partitions", return_value=[{"ref": {}}]), \
                patch.object(priority, "build_plan", return_value={"days": {"2026-12-02": {}}}), \
                patch.object(priority, "day_reference", return_value=range(10)), \
                patch.object(priority, "inspect_day", return_value={"complete": True}) as inspection:
            self.assertTrue(priority._minute_ready(None, "2026-12-02", 10))
            self.assertFalse(priority._minute_ready(None, "2026-12-02", 9))
            inspection.return_value = {"complete": False}
            self.assertFalse(priority._minute_ready(None, "2026-12-02", 10))
        with patch.object(priority, "audit_stock_day", return_value={"expected": 10, "status": "complete"}) as audit:
            self.assertTrue(priority._auction_ready(None, "2026-12-02", 10))
            audit.return_value["status"] = "incomplete"
            self.assertFalse(priority._auction_ready(None, "2026-12-02", 10))

    def test_midnight_rejects_next_transfer_before_reservation(self):
        with TemporaryDirectory() as directory:
            clock = [999.0]
            controller = RequestController(SimpleNamespace(state=Path(directory)), policy=RequestPolicy(),
                                           clock=lambda: clock[0], admission_until=1000.0)
            first = controller.acquire(0, "authentication")
            controller.finish(first, 8)
            clock[0] = 1000.0
            for kind in ("authentication", "business"):
                with self.assertRaisesRegex(RequestControlError, "history_billing_day_ended"):
                    controller.acquire(0, kind)
            with controller._connection() as db:
                self.assertEqual(db.execute("select count(*) from network_attempts").fetchone()[0], 1)
