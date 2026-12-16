"""合成核验，覆盖时点、身份、跨月与收益隔离。"""

from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core import financial_bridge as bridge
from quant_core import financial_bridge_labels as labels
from quant_core.forward_finance_inputs import DISCLOSURES, FIELDS


class FinancialBridgeTests(unittest.TestCase):
    def setUp(self):
        self.code = "000001.SZ"
        self.ids = pd.Series({self.code: self.code})
        self.calendar = ["2026-11-02", "2026-11-03"]
        self.clock = pd.Timestamp("2026-11-02T21:00:00+08:00")
        self.frame = pd.DataFrame(
            [
                dict(
                    stock_code=self.code,
                    security_id=self.code,
                    trade_date=pd.Timestamp("2026-11-02"),
                    report_period=pd.Timestamp("2026-09-30"),
                    disclosure_date=pd.Timestamp("2026-10-20"),
                    report_version_date=pd.Timestamp("2026-10-20"),
                    ep_annual_csmar_date=pd.NaT,
                    identity_warning=False,
                    market_cap_cny=100.0,
                    ep=-0.06,
                    bp=0.82,
                    parent_profit_ttm_cny=-6.0,
                    ordinary_book_cny=82.0,
                    ep_state="verified_parent_ttm",
                    bp_state="verified_ordinary_book",
                    finance_checked=True,
                    finance_check_reason="version_keys_and_disclosures_checked",
                    cap_received_at=self.clock,
                    filings_received_at=self.clock,
                    disclosures_received_at=self.clock,
                    finance_checked_at=self.clock,
                    market_cap_reason="ok",
                    retry_pending=False,
                    ep_matches=True,
                    bp_matches=True,
                    cap_matches=True,
                    receipt_matches=True,
                )
            ]
        )

    def derive(self, **kwargs):
        return bridge._derive(self.frame.assign(**kwargs), self.ids, self.calendar)

    def test_loss_and_ordinary_book_use_same_positive_market_cap(self):
        result = self.derive()
        np.testing.assert_allclose(result[bridge.VALUATIONS].iloc[0], [np.log(100.0), -0.06, 0.82])
        self.assertTrue(result.receipts_before_0915.all())
        self.assertTrue(result.report_clock_ok.all())
        json.dumps(bridge._summary(result), allow_nan=False)

    def test_late_checks_remain_historical_only(self):
        bad = self.derive(receipt_matches=False)
        self.assertFalse(bad.receipts_before_0915.any())
        self.assertTrue(bad[bridge.VALUATIONS[1:]].isna().all().all())
        exact = pd.Timestamp("2026-11-03T09:15:00+08:00")
        result = self.derive(finance_checked_at=exact)
        self.assertFalse(result.receipts_before_0915.any())
        self.assertTrue(result[bridge.VALUATIONS].notna().all().all())
        self.assertTrue(
            self.derive(finance_checked_at=exact - pd.Timedelta(seconds=1)).receipts_before_0915.all()
        )
        self.calendar = self.calendar[:1]
        self.assertFalse(self.derive().receipts_before_0915.any())

    def test_same_day_correction_and_age_do_not_pass(self):
        for attrs in (
            {"report_version_date": pd.Timestamp("2026-11-02")},
            {"disclosure_date": pd.Timestamp("2026-11-02")},
            {"report_period": pd.Timestamp("2025-12-31")},
            {"disclosure_date": pd.NaT},
            {"finance_checked": False},
        ):
            with self.subTest(attrs=attrs):
                row = self.derive(**attrs)
                self.assertTrue(row[bridge.VALUATIONS[1:]].isna().all().all())
                self.assertTrue(row[bridge.VALUATIONS[0]].notna().all())

    def test_conflicts_are_scoped_and_missing_values_not_zero(self):
        for attrs in (
            {"ep_matches": False},
            {"ep": -0.05},
            {"parent_profit_ttm_cny": np.nan},
            {"ep_state": "component_missing_or_revised"},
            {"ep_annual_csmar_date": pd.Timestamp("2026-11-03")},
        ):
            with self.subTest(attrs=attrs):
                row = self.derive(**attrs)
                self.assertTrue(row[bridge.VALUATIONS[1]].isna().all())
                self.assertTrue(row[bridge.VALUATIONS[2]].notna().all())

    def test_unknown_id_cap_conflict_and_early_receipt_preserve_denominator(self):
        for attrs in (
            {"security_id": "other"},
            {"identity_warning": True},
            {"market_cap_cny": 0.0},
            {"market_cap_reason": "conflict"},
            {"cap_matches": False},
            {"retry_pending": True},
            {"cap_received_at": self.clock - pd.Timedelta(hours=7)},
        ):
            with self.subTest(attrs=attrs):
                result = self.derive(**attrs)
                self.assertEqual(len(result), 1)
                self.assertTrue(result[bridge.VALUATIONS].isna().all().all())

    def test_identity_and_month_boundaries(self):
        one = self.frame[bridge.KEY]
        prior = one.assign(trade_date=pd.Timestamp("2026-10-30"), security_id="previous")
        self.assertEqual(bridge._seams(pd.concat([prior, one]))[0]["identity_changes"], 1)
        with self.assertRaises(ValueError):
            bridge._check_keys(one, prior)
        with self.assertRaises(ValueError):
            bridge._check_keys(pd.concat([one, one]), one)

    def test_anchor_cannot_substitute_parent_equity_or_overwrite_a_null(self):
        prior = self.derive()
        anchor = self.frame.assign(vendor_positive_market_cap_cny=100.0)
        bridge._check_anchor(anchor, prior)
        with self.assertRaises(ValueError):
            bridge._check_anchor(anchor.assign(ordinary_book_cny=100.0), prior)
        with self.assertRaises(ValueError):
            bridge._check_anchor(anchor.assign(parent_profit_ttm_cny=np.nan), prior)

    def test_replay_uses_previous_editions_and_rejects_bad_anchor(self):
        # 同日发布的新更正不得倒灌，也不能靠改报表日期掩盖已替换的原值。
        day = self.calendar[0]
        periods = [
            ("2025q3", "20251020", 60),
            ("2025q4", "20260321", 43),
            ("2026q3", "20261020", 11),
            ("2026q3", "20261102", 77),
        ]
        reports = pd.DataFrame(
            [[self.code, q, d, 0, value, 100.0] for q, d, value in periods], columns=FIELDS
        ).assign(received_at=self.clock)
        disclosures = pd.DataFrame(
            [
                [self.code, pd.Period(q.upper(), freq="Q").end_time.strftime("%Y%m%d"), d, d]
                for q, d, _ in periods[:3]
            ],
            columns=DISCLOSURES,
        ).assign(received_at=self.clock)
        anchor = self.frame[
            ["stock_code", "security_id", "report_period", "ordinary_book_cny", "parent_profit_ttm_cny"]
        ].assign(
            trade_date=pd.Timestamp("2026-10-30"),
            first_disclosure=pd.Timestamp("2026-10-20"),
            parent_equity_end_cny=100.0,
        )
        books = pd.DataFrame(columns=["issuer", "quarter", "csmar_disclosed", "csmar_parent", "csmar_book"])
        books = books.astype(
            {"csmar_disclosed": "datetime64[ns]", "csmar_parent": float, "csmar_book": float}
        )
        caps = pd.DataFrame(
            [
                dict(
                    stock_code=self.code,
                    cap_day=pd.Timestamp(day),
                    market_cap=100.0,
                    cap_batch="cap",
                    cap_received_at=self.clock,
                    market_cap_reason="ok",
                )
            ]
        )
        raw = self.frame.assign(cap_batch="cap", report_adjustment_observed=False)
        source = dict(
            trade_date=day,
            finance=dict(
                source={"sha256": "ledger"},
                checked_at=self.clock,
                retry_pending=False,
            ),
        )
        manifest = dict(
            kind="closing_finance_v1",
            versions="reports",
            disclosure_dates="dates",
            through=day,
            codes=[self.code],
            pending_codes={},
            checked_at=self.clock,
            cap_receipts=[],
            anchor="a",
        )
        close = dict(
            days={day: dict(source={"sha256": "src"}, summary=dict(securities=1, retry_pending=False))}
        )
        reader = SimpleNamespace(
            file=lambda r: r, json=lambda ref: source if ref["sha256"] == "src" else manifest
        )
        with (
            patch.object(bridge, "_caps", return_value=caps),
            patch.object(
                bridge.data_api,
                "read_pinned_parquet",
                side_effect={"reports": reports, "dates": disclosures}.get,
            ),
        ):
            replay = bridge._replay(reader, close, raw, anchor, books, {"anchor": "a"})
            self.assertTrue(replay[["cap_matches", "ep_matches", "bp_matches"]].all().all())
            changed = bridge._replay(reader, close, raw.assign(ep=0.60), anchor, books, {"anchor": "a"})
            self.assertFalse(changed.ep_matches.any())
            with self.assertRaises(ValueError):
                bridge._replay(reader, close, raw, anchor, books, {"anchor": "other"})


class LabelBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range("2026-11-02", periods=22)
        self.keys = pd.DataFrame(dict(trade_date=self.days[:2], stock_code="000001.SZ", security_id="s"))
        self.archive = self.keys.assign(entry_date=self.days[1:3])
        for h in labels.HORIZONS:
            self.archive[f"exit_date_{h}d"] = [self.days[h + 1], self.days[h + 2] if h < 20 else pd.NaT]
            self.archive[f"return_{h}d"] = [0.05, np.nan]

    def test_mature_missing_awaiting_and_unpublished_are_distinct(self):
        got = labels._labels(self.keys, self.days, self.archive)
        self.assertEqual(got["20"]["awaiting"], 1)
        self.assertEqual(got["20"]["valid"], 1)
        self.assertEqual(got["5"]["matured_unavailable"], 1)
        self.assertEqual(labels._labels(self.keys, self.days)["5"]["matured_unpublished"], 2)
        # 更晚发布的月表不能把截点以后的报价当作已经成熟。
        before = labels._labels(self.keys, self.days[:6], self.archive)
        self.assertEqual(before["5"]["awaiting"], 2)
        self.assertEqual(before["5"]["valid"], 0)

    def test_invalid_dates_duplicate_and_orphan_labels_fail(self):
        for bad in (
            self.archive.assign(exit_date_5d=self.days[2]),
            self.archive.assign(exit_date_5d=pd.NaT),
            self.archive.assign(entry_date=self.days[3]),
            self.archive.assign(entry_date=self.days[-1] + pd.Timedelta(days=1)),
            self.archive.iloc[:1],
            pd.concat([self.archive, self.archive]),
        ):
            with self.assertRaises(ValueError):
                labels._labels(self.keys, self.days, bad)


if __name__ == "__main__":
    unittest.main()
