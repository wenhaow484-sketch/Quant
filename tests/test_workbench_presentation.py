"""Semantic and unit checks for display adapters, independent of Streamlit."""
import io
import unittest

import numpy as np
import pandas as pd

from legacy_ui.presentation import (HELP, export_csv, is_percent, label, money, percent,
                             table_values, translate_hover)


class PresentationTests(unittest.TestCase):
    def test_display_keeps_numeric_precision_nulls_and_selection_identity(self):
        source = pd.DataFrame({"stock_code": ["600811.SH", "000001.SZ"],
                               "net_pnl": [-390864.212345, np.nan],
                               "outcome": ["delisted_recovery_unknown", "on_time_sale"],
                               "label_open_post_20": [np.nan, .1256789]}, index=[9, 2])
        original = source.copy(deep=True)
        display = table_values(source)
        pd.testing.assert_frame_equal(source, original)
        self.assertEqual(display.index.tolist(), [9, 2])
        self.assertEqual(display.stock_code.tolist(), source.stock_code.tolist())
        pd.testing.assert_series_equal(display.net_pnl, source.net_pnl)
        self.assertTrue(pd.isna(display.label_open_post_20.iloc[0]))
        self.assertIn("回收未知", display.outcome.iloc[0])
        # Selecting any displayed row still resolves to the same raw source row.
        self.assertEqual(source.iloc[1].outcome, "on_time_sale")
        dates = pd.DataFrame({"sale_date": pd.to_datetime(["2025-03-11", None])})
        self.assertEqual(table_values(dates).sale_date.tolist(), ["2025-03-11", "未知"])
        self.assertTrue(pd.isna(dates.sale_date.iloc[1]))

    def test_percentage_currency_and_correlation_have_distinct_units(self):
        self.assertEqual(percent(.125), "12.50%")
        self.assertEqual(percent(float("nan")), "未知")
        self.assertEqual(money(-123456), "-12.35 万元")
        self.assertEqual(money(1e8), "1.00 亿元")
        self.assertEqual(money(float("nan")), "未知")
        for column in ("label_open_post_20", "median_vol", "max_drawdown", "total_return_median"):
            self.assertTrue(is_percent(column))
        self.assertFalse(is_percent("rank_ic"))
        self.assertFalse(is_percent("xgb_rank"))
        self.assertIn("后复权", HELP["realized_vol"])
        self.assertIn("ln（近5", HELP["amount_ratio"])

    def test_quantile_positions_are_explicit_and_exports_stay_raw(self):
        source = pd.DataFrame({"return_quantiles": [np.array([-.4, -.2, .01, .5])],
                               "score_quantiles": [[.01, .03, .05]], "tier": ["Top4"]})
        before = export_csv(source, {"data": "a" * 64, "review": "b" * 64})
        display = table_values(source)
        self.assertEqual(display.return_quantiles[0], "P1 -40.00% / P5 -20.00% / P50 1.00% / P95 50.00%")
        self.assertEqual(before, export_csv(source, {"data": "a" * 64, "review": "b" * 64}))
        output = pd.read_csv(io.BytesIO(before))
        self.assertEqual(output.version_review[0], "b" * 64)
        self.assertIn("return_quantiles", output)
        self.assertNotIn("P50", output.return_quantiles[0])

    def test_chinese_labels_do_not_modify_plotly_placeholders(self):
        raw = "xgb_rank=%{customdata[0]}<br>label_open_post_20=%{y:.2%}<extra></extra>"
        translated = translate_hover(raw)
        self.assertIn("当日预测排名=%{customdata[0]}", translated)
        self.assertIn("未来20日可观察价格收益=%{y:.2%}", translated)
        self.assertEqual(label("xgb_rank_ic"), "XGBoost · RankIC（排名相关性）")
        self.assertEqual(label("unrecognized"), "unrecognized")
