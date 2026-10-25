"""仅使用合成数据验证结构与保守金融约束，不代表供应商真实数据可信。"""

import json
import unittest

import pandas as pd

from quant_core.normalize import KEYS, SCHEMAS, build_universe, empty_table, normalize
from quant_core.quality import validate_core


META = {"batch_id": "synthetic-batch", "fetched_at": "2026-10-25T01:02:03Z", "params": {}}


def daily(symbol="000001.SZ", day="20230103", **changes):
    row = dict(symbol=symbol, date=day, open=10, high=11, low=9, close=10.5,
               volume=100, amount=1000, trade_status=0)
    row.update(changes)
    return row


class NormalizationTests(unittest.TestCase):
    def test_code_suffix_units_and_raw_untouched(self):
        raw = pd.DataFrame([daily(" 000001.sz ")])
        original = raw.copy(deep=True)
        name, core = normalize("get_stock_daily", raw, META)
        self.assertEqual(name, "daily_prices")
        self.assertEqual(core.stock_code.iloc[0], "000001.SZ")
        self.assertEqual(core.trade_date.iloc[0], pd.Timestamp("2023-01-03"))
        self.assertEqual(core.volume_unit.iloc[0], "unknown")
        self.assertTrue(pd.isna(core.is_suspended.iloc[0]))
        self.assertEqual(core.observed_at.iloc[0].utcoffset().total_seconds(), 0)
        pd.testing.assert_frame_equal(raw, original)
        self.assertTrue(validate_core({name: core})["structural_pass"])

    def test_empty_every_endpoint_and_json_report(self):
        for endpoint in ("get_stock_daily", "get_stock_detail", "get_stock_status_change", "get_trade_cal"):
            name, core = normalize(endpoint, pd.DataFrame(), META)
            self.assertEqual(list(core), list(SCHEMAS[name]))
            self.assertTrue(validate_core({name: core})["structural_pass"])
        report = validate_core({name: empty_table(name) for name in SCHEMAS})
        self.assertFalse(report["research_ready"])
        self.assertEqual(report["overall"], "UNVERIFIED")
        json.dumps(report, ensure_ascii=False)

    def test_no_bare_code_inference_or_date_guess(self):
        name, core = normalize("get_stock_daily", pd.DataFrame([daily("000001", "20230103.0")]), META)
        self.assertEqual(len(core), 1)
        checks = {x["check"] for x in validate_core({name: core})["structural_findings"]}
        self.assertIn("invalid_stock_code", checks)
        self.assertIn("null:trade_date", checks)
        with self.assertRaises(ValueError):
            build_universe(core)

    def test_nonempty_unknown_schema_is_not_success(self):
        name, core = normalize("get_stock_daily", pd.DataFrame({"unexpected": [1]}), META)
        self.assertEqual(len(core), 1)
        self.assertFalse(validate_core({name: core})["structural_pass"])

    def test_duplicates_deduplicate_but_conflicts_fail(self):
        name, core = normalize("get_stock_daily", pd.DataFrame([daily(), daily()]), META)
        self.assertEqual(len(core), 1)
        _, conflict = normalize("get_stock_daily", pd.DataFrame([daily(), daily(close=10.2)]), META)
        report = validate_core({name: conflict})
        self.assertFalse(report["structural_pass"])
        self.assertIn("conflicting_business_keys", {x["check"] for x in report["structural_findings"]})

    def test_invalid_ohlc_and_nonfinite_negative_values(self):
        name, core = normalize("get_stock_daily", pd.DataFrame([daily(high=8, volume=-1, amount=float("inf"))]), META)
        checks = {x["check"] for x in validate_core({name: core})["structural_findings"]}
        self.assertTrue({"invalid_ohlc", "negative:volume_native", "nonfinite:amount_native"}.issubset(checks))

    def test_detail_snapshot_never_becomes_historical_pool(self):
        raw = pd.DataFrame([dict(symbol="002411.SZ", name="退市样本", listed_date="20100525",
                                 de_listed_date="20230712", status=0)])
        meta = META | {"params": {"date": "20200102"}}
        name, core = normalize("get_stock_detail", raw, meta)
        self.assertEqual(core.delisted_date.iloc[0], pd.Timestamp("2023-07-12"))
        self.assertEqual(core.requested_asof_date.iloc[0], pd.Timestamp("2020-01-02"))
        self.assertFalse(core.historical_fields_verified.iloc[0])
        self.assertEqual(KEYS[name], ("stock_code", "raw_batch_id"))
        self.assertFalse(validate_core({name: core})["research_ready"])

    def test_events_announced_after_effective_not_available_in_past(self):
        raw = pd.DataFrame([dict(symbol="002411.SZ", date="20200106", change_date="20200103",
                                 type="撤销退市风险警示并实施其他风险警示", name="*ST样本", description="合成")])
        name, core = normalize("get_stock_status_change", raw, META)
        self.assertEqual(core.available_at.iloc[0], pd.Timestamp("2020-01-07"))
        self.assertNotIn("NORMAL", core.astype(str).to_string())
        _, again = normalize("get_stock_status_change", raw, META | {"batch_id": "other"})
        self.assertEqual(core.event_id.iloc[0], again.event_id.iloc[0])
        core.loc[0, "available_at"] = pd.Timestamp("2020-01-06")
        self.assertFalse(validate_core({name: core})["structural_pass"])

    def test_missing_bar_is_unknown_and_position_survives(self):
        _, core = normalize("get_stock_daily", pd.DataFrame([
            daily("000001.SZ", "20230103"), daily("000002.SZ", "20230104")]), META)
        universe = build_universe(core)
        self.assertEqual(len(universe), 4)
        self.assertEqual((~universe.bar_present).sum(), 2)
        self.assertTrue(universe.is_suspended.isna().all())
        self.assertTrue(universe.tradable_for_new_entry.isna().all())
        self.assertTrue(universe.keep_existing_position.all())
        self.assertTrue(universe.listed_asof.isna().all())
        self.assertTrue(validate_core({"universe": universe})["structural_pass"])

    def test_known_suspended_cannot_open_but_keep_position(self):
        _, core = normalize("get_stock_daily", pd.DataFrame([daily()]), META)
        core.loc[0, "is_suspended"] = True
        universe = build_universe(core)
        self.assertFalse(universe.tradable_for_new_entry.iloc[0])
        self.assertTrue(universe.keep_existing_position.iloc[0])

    def test_calendar_does_not_expand_exchange(self):
        name, core = normalize("get_trade_cal", pd.DataFrame({"nature_date": ["20230103"], "is_trade": [1]}),
                               META | {"params": {"exchange": "SH"}})
        self.assertEqual(core.exchange.tolist(), ["SH"])
        self.assertTrue(core.is_trading_day.iloc[0])
        self.assertTrue(validate_core({name: core})["structural_pass"])

    def test_required_metadata_and_missing_columns(self):
        with self.assertRaises(ValueError):
            normalize("get_stock_daily", pd.DataFrame([daily()]), {})
        report = validate_core({"daily_prices": pd.DataFrame({"stock_code": ["000001.SZ"]})})
        self.assertFalse(report["structural_pass"])

    def test_query_date_boundary_never_silently_accepts_future_response(self):
        with self.assertRaises(ValueError):
            normalize("get_stock_daily", pd.DataFrame([daily(day="20230105")]),
                      META | {"params": {"start_date": "20230103", "end_date": "20230104"}})

    def test_optional_invalid_dates_and_boolean_types_fail(self):
        with self.assertRaises(ValueError):
            normalize("get_stock_detail", pd.DataFrame([dict(symbol="000001.SZ", listed_date="not-date")]), META)
        name, core = normalize("get_stock_daily", pd.DataFrame([daily()]), META)
        core["is_suspended"] = "maybe"
        report = validate_core({name: core})
        self.assertIn("invalid_boolean:is_suspended", {x["check"] for x in report["structural_findings"]})

    def test_response_symbols_must_be_subset_of_explicit_request(self):
        with self.assertRaises(ValueError):
            normalize("get_stock_daily", pd.DataFrame([daily("000002.SZ")]),
                      META | {"params": {"symbol": ["000001.SZ"]}})
        _, core = normalize("get_stock_daily", pd.DataFrame([daily()]),
                            META | {"params": {"symbol": ["000001.SZ", "000002.SZ"]}})
        self.assertEqual(len(core), 1)

    def test_calendar_conflicting_returned_exchange_is_rejected(self):
        with self.assertRaises(ValueError):
            normalize("get_trade_cal", pd.DataFrame({"nature_date": ["20230103"], "is_trade": [1], "exchange": ["SZ"]}),
                      META | {"params": {"exchange": "SH"}})

    def test_optional_zero_date_placeholders_are_unknown_and_raw_untouched(self):
        for placeholder in ("", "0000-00-00", "00000000"):
            raw = pd.DataFrame([dict(symbol="000001.SZ", name="合成证券", listed_date="19910403",
                                     de_listed_date=placeholder, status=1)])
            original = raw.copy(deep=True)
            name, core = normalize("get_stock_detail", raw, META)
            self.assertTrue(pd.isna(core.delisted_date.iloc[0]))
            self.assertFalse(core.historical_fields_verified.iloc[0])
            self.assertTrue(validate_core({name: core})["structural_pass"])
            pd.testing.assert_frame_equal(raw, original)
        for invalid in ("0000-01-01", "20230230", "not-date"):
            with self.assertRaises(ValueError):
                normalize("get_stock_detail", pd.DataFrame([dict(symbol="000001.SZ", de_listed_date=invalid)]), META)


if __name__ == "__main__":
    unittest.main()
