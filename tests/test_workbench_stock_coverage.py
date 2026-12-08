import unittest

import pandas as pd

from quant_core.workbench_stock_coverage import audit_stock_day, reconcile_stock_day


def member(code, suspended):
    return dict(stock_code=code, in_trade_list=not suspended, in_suspended_list=suspended,
                is_suspended=suspended, identity_warning=False, suspension_evidence_id="status",
                trade_evidence_id=None if suspended else "trading", trade_market_response=True,
                suspended_market_response=True)


def daily(code, suspended=False):
    return dict(stock_code=code, open=10, high=11, low=9, close=10.5, units_verified=True,
                trade_status_native=int(suspended), raw_batch_id="source", volume_shares=0 if suspended else 10,
                amount_cny=0 if suspended else 100)


class StockDayCoverageTests(unittest.TestCase):
    def setUp(self):
        self.roster = pd.DataFrame([member("000001.SZ", False), member("600001.SH", True)])

    def test_independent_roster_preserves_missing_stock_and_halt_evidence(self):
        single = pd.DataFrame([daily("000001.SZ")])
        result = reconcile_stock_day(self.roster, single, "daily", raw_missing={"600001.SH"}, audit_reference="quality-manifest")
        self.assertEqual((result["expected"], result["accepted"], result["suspended"], result["pending"],
                          result["raw_missing"]), (2, 1, 0, 1, 1))
        self.assertEqual(result["details"][0]["stock_code"], "600001.SH")
        self.assertIn("停牌名单已确认", result["details"][0]["reason"])
        detail = result["details"][0]
        self.assertEqual(detail["suspension_evidence_id"], "status")
        self.assertIsNone(detail["market_evidence"])
        self.assertIn("日线原包批次：未提供", detail["evidence"])
        self.assertIn("quality-manifest", detail["evidence"])
        self.assertEqual(result["status"], "incomplete")
        # A missing published row alone does not prove a missing source observation.
        present_raw = reconcile_stock_day(self.roster, single, "daily", raw_missing=set())
        self.assertEqual(present_raw["raw_missing"], 0)
        self.assertIn("发布记录", present_raw["details"][0]["reason"])

    def test_confirmed_halt_is_separate_from_normal_and_unknown(self):
        bars = pd.DataFrame([daily("000001.SZ"), daily("600001.SH", True)])
        result = reconcile_stock_day(self.roster, bars, "daily", raw_missing=set())
        self.assertEqual((result["status"], result["accepted"], result["suspended"]), ("complete", 1, 1))
        self.assertEqual(result["details"][0]["market_evidence"], "source")
        self.roster.loc[1, "suspension_evidence_id"] = None
        result = reconcile_stock_day(self.roster, bars, "daily", raw_missing=set())
        self.assertEqual((result["suspended"],result["pending"]), (0, 1))
        self.assertIn("证据不足", result["details"][0]["reason"])
        self.assertIsNone(result["details"][0]["suspension_evidence_id"])

    def test_field_gaps_and_unexpected_keys(self):
        normal = daily("000001.SZ") | {"high": 8}
        bars = pd.DataFrame([normal, daily("600001.SH", True), daily("600999.SH")])
        result = reconcile_stock_day(self.roster, bars, "daily", raw_missing=set())
        self.assertEqual((result["pending"],result["unexpected"],result["status"]), (1,1,"incomplete"))
        self.assertIsNone(result["details"][-1]["suspension_evidence_id"])
        with self.assertRaisesRegex(ValueError, "重复"):
            reconcile_stock_day(self.roster, pd.concat([bars, bars]), "daily")

    def test_suspended_auction_requires_actual_nulls_or_verified_zero(self):
        rows = pd.DataFrame([
            dict(stock_code="000001.SZ", verification_status="verified",status="no_trade",
                 auction_price=None,auction_volume_shares=0,auction_amount_cny=0),
            dict(stock_code="600001.SH",verification_status="unavailable",status="suspended_missing_auction",
                 auction_price=None,auction_volume_shares=None,auction_amount_cny=None),
        ])
        result = reconcile_stock_day(self.roster, rows, "opening_auction")
        self.assertEqual((result["accepted"],result["suspended"],result["pending"]), (1,1,0))
        bad = rows.astype({"auction_volume_shares":"object"})
        bad.loc[1,"auction_volume_shares"] = "unknown"
        bad.loc[0,"verification_status"] = "screen_unverified"
        result = reconcile_stock_day(self.roster, bad, "opening_auction")
        self.assertEqual(result["pending"],2)

    def test_minute_halt_no_rows_is_allowed_but_quantity_must_be_verified_for_trades(self):
        rows = pd.DataFrame([
            dict(stock_code="000001.SZ",status="accepted",is_suspended=False,n=240,shares_verified=True,cny_verified=False),
            dict(stock_code="600001.SH",status="suspended_no_rows",is_suspended=True,n=None,shares_verified=False,cny_verified=False),
        ])
        result = reconcile_stock_day(self.roster, rows, "minute_bars")
        self.assertEqual((result["accepted"],result["suspended"],result["pending"]), (0,1,1))
        self.assertIsNone(result["raw_missing"])

    def test_no_roster_and_event_domain_have_no_invented_denominator(self):
        missing = reconcile_stock_day(pd.DataFrame(),pd.DataFrame(),"daily")
        self.assertEqual(missing["status"],"unverified")
        self.assertIsNone(missing["expected"])
        event = audit_stock_day(None,"lhb","2026-11-27")
        self.assertEqual(event["status"],"not_applicable")
        self.assertIsNone(event["expected"])
