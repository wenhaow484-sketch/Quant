"""A data window admits only the horizons actually verified in that publication."""

from importlib.util import find_spec
import unittest


@unittest.skipUnless(find_spec("streamlit"), "Streamlit workbench environment required")
class EarlyHistoryViewTests(unittest.TestCase):
    def test_quote_review_requires_same_plan_prices_and_lifecycle_evidence(self):
        from unittest.mock import Mock

        from ui.early_quote_review import selected_review

        pin = dict(period="2019-07", review="review", addendum="addendum")
        review = dict(
            history_plan="history",
            period=pin["period"],
            price_plan="prices",
            exchange_notice={"archived": "notice"},
            raw_price="raw",
            raw_suspension="matrix",
        )
        quality = {"lifecycle_addendum": "addendum"}
        reader = Mock()
        addendum = {"conflict_review": "review"}
        reader.json.side_effect = {"review": review, "quality": quality, "addendum": addendum}.__getitem__
        monthly = {"2019-07": dict(price_plan="prices", base_core={"quality": "quality"})}
        self.assertIsNone(selected_review(reader, pin, "history", {}))
        self.assertIs(selected_review(reader, pin, "history", monthly), review)
        self.assertEqual([call.args[0] for call in reader.file.call_args_list], ["notice", "raw", "matrix"])
        addendum["conflict_review"] = "different"
        with self.assertRaisesRegex(ValueError, "补充证据"):
            selected_review(reader, pin, "history", monthly)
        with self.assertRaisesRegex(ValueError, "计划"):
            selected_review(reader, pin, "other", monthly)
        quality.clear()
        self.assertIsNone(selected_review(reader, pin, "history", monthly))
        monthly["2019-07"]["price_plan"] = "other-prices"
        self.assertIsNone(selected_review(reader, pin, "history", monthly))

    def test_core_open_label_and_research_coverage_remain_separate(self):
        from ui.early_history import stage_rows

        periods = ["2019-01", "2019-02", "2019-03"]
        plan = {"tasks": [{"kind": "month", "period": day} for day in periods]}
        open_row = {
            "financial_pass": True,
            "coverage_complete": True,
            "security_days": 14,
            "verified_open": 12,
        }
        view = {
            "progress": {"months": {"2019-01": {}, "2019-02": {}}},
            "open": {"monthly": {"2019-01": open_row}},
            "windows": {"2019-01": {"statistics": {"5": {"valid": 8}, "20": {"valid": 0}}}},
            "labels": {"months": {"2019-02": {"state": "BLOCKED", "reason": "bridge_missing"}}},
        }
        frame = stage_rows(plan, view, "2018–2020").set_index("月份")
        self.assertEqual(frame.loc["2019-01", "跨月报价标签"], "独立窗口发布")
        self.assertEqual(frame.loc["2019-01", "20 日有效报价数"], 0)
        self.assertTrue(frame["10 日有效报价数"].isna().all())
        self.assertEqual(frame.loc["2019-02", "Core"], "已发布")
        self.assertEqual(frame.loc["2019-02", "复权开盘核验"], "待验收")
        self.assertIn("bridge_missing", frame.loc["2019-02", "跨月报价标签"])
        self.assertEqual(frame.loc["2019-03", "Core"], "待发布")
        self.assertTrue(frame["正式研究准入"].eq("未准入").all())

    def test_price_bands_reconcile_and_unpublished_month_stays_unknown(self):
        from ui.early_history import band_rows

        report = {
            "rows": 7,
            "counts": [
                {"regime": "one", "state": "matches_standard_formula", "rows": 5},
                {"regime": "other", "state": "matches_standard_formula", "rows": 1},
                {"regime": "other", "state": "suspended", "rows": 1},
            ],
        }
        months = {"monthly": {"2019-01": {"rules": report}}}
        table = band_rows(["2019-01", "2019-02"], months).set_index("月份")
        self.assertEqual(table.loc["2019-01", "符合常规公式"], 6)
        self.assertEqual(table.loc["2019-01", "状态或例外待证"], 0)
        self.assertTrue(table.loc["2019-02"].isna().all())
        report["rows"] = 8
        with self.assertRaisesRegex(ValueError, "分母"):
            band_rows(["2019-01"], months)

    def test_seam_cannot_move_to_another_month_or_denominator(self):
        from types import SimpleNamespace
        from ui.early_history import seam_summary

        dates = ["2020-12", "2021-01"]
        rows = {
            m: dict(base_core=m, open_selection=m + "-open", security_days=n) for m, n in zip(dates, [2, 3])
        }
        plan = {"source_versions": dates}
        seam = dict(
            left=dates[0],
            right=dates[1],
            plan="history",
            opened="open",
            source_versions=dates,
            research_ready=False,
            passed=True,
            close_bridge="close",
            bridge_plan="plan",
            open_proofs=["proof"],
        )
        close = {
            "plan": plan,
            "pass": True,
            "raw_references": ["batch"],
            "aggregate_comparison": {"pass": True, "expected_keys": 5, "returned_keys": 5},
        }
        proof = {
            "probe_reference": "batch",
            "pass": True,
            "periods": dates,
            "core_references": [rows[m]["open_selection"] for m in dates],
            "verified_keys": 5,
            "expected_keys": 5,
            "maximum_price_differences": {"open_post": 0, "close_post": 0},
        }
        reader = SimpleNamespace(
            json={"open": {"monthly": rows}, "close": close, "plan": plan, "proof": proof}.__getitem__
        )
        self.assertIn("核验 5 个证券日", seam_summary(reader, seam, "history", rows))
        self.assertIsNone(seam_summary(reader, seam, "history", {dates[1]: rows[dates[1]]}))
        self.assertIsNone(
            seam_summary(
                reader, seam, "history", rows | {dates[0]: rows[dates[0]] | {"open_selection": "other"}}
            )
        )
        close["aggregate_comparison"]["returned_keys"] = 4
        with self.assertRaisesRegex(ValueError, "分母"):
            seam_summary(reader, seam, "history", rows)
