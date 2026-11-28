"""Daily coverage must stay pinned to one release while the user drills into a stock."""

from importlib.util import find_spec
from types import ModuleType
import sys
import unittest
from unittest.mock import Mock, patch

import pandas as pd


@unittest.skipUnless(find_spec("streamlit"), "Streamlit workbench environment required")
class ClosingQualityUITests(unittest.TestCase):
    app_source = "from ui.closing_quality import closing_quality\nclosing_quality(None)"

    def setUp(self):
        self.source = ModuleType("quant_core.closing_update")
        self.source.latest = Mock()
        self.source.load_day = Mock()
        modules = patch.dict(sys.modules, {"quant_core.closing_update": self.source})
        modules.start()
        self.addCleanup(modules.stop)

    def app(self):
        from streamlit.testing.v1 import AppTest
        return AppTest.from_string(self.app_source).run(timeout=20)

    def test_dates_fields_missing_reasons_and_security_filter(self):
        dates = ["2026-11-23", "2026-11-24"]
        older, newer = dates
        data = pd.DataFrame({
            "stock_code": ["000001.SZ", "600000.SH"], "close": [2., 3.], "open": [2., 3.],
            "low": [2., 3.], "high": [2., 3.], "volume_shares": [10., 20.], "amount_cny": [20., 60.],
            "market_cap_cny": [100., float("nan")], "market_cap_reason": ["ok", "conflict"],
            "finance_checked": [True, True], "ep": [-0.1, float("nan")], "bp": [.92, float("nan")],
            "ep_state": ["verified_parent_ttm", "component_missing_or_revised"],
        })
        release = dict(as_of="2026-11-25", dates=dates, published_at="2026-11-25T10:00:00+00:00",
                       summary=[dict(trade_date=day, securities=2, price_complete=2, volume_amount_complete=2,
                                     cap_complete=1, finance_checked=2, ep_complete=1, bp_complete=1) for day in dates])
        self.source.latest.return_value = release
        self.source.load_day.side_effect = lambda _, day, release: data.assign(trade_date=pd.Timestamp(day))
        app = self.app()
        self.assertFalse(app.exception)
        self.assertIn("数据截至 " + newer, app.markdown[0].value)
        self.assertIn("目标截止 2026-11-25", app.markdown[0].value)
        self.assertEqual(app.selectbox(key="closing_field").value, "market_cap_cny")
        app.selectbox(key="closing_field").set_value("close").run()
        self.assertEqual(app.info[0].value, "当日该字段全部有值。")
        app.selectbox(key="closing_day").set_value(older).run()
        app.selectbox(key="closing_field").set_value("ep").run()
        html = "".join(e.value for e in app.get("html"))
        self.assertIn("600000.SH", html)
        self.assertIn("供应商日市值来源冲突；归母净利润 TTM 所需分项缺失或有修订", html)
        self.assertNotIn("000001.SZ", html)
        app.radio(key="closing_scope").set_value("全部证券").run()
        app.text_input(key="closing_search").set_value("000001.sz").run()
        html = "".join(e.value for e in app.get("html"))
        self.assertIn("000001.SZ", html)
        self.assertIn("-10.000%", html)
        self.assertNotIn("600000.SH", html)
        self.source.load_day.assert_called_with(None, older, release=release)
        self.assertFalse(app.exception)

    def test_no_release_and_corrupt_release_stay_visible(self):
        self.source.latest.return_value = None
        app = self.app()
        self.assertIn("尚无已发布", app.info[0].value)
        self.source.latest.side_effect = ValueError("文件哈希错误")
        app.run()
        self.assertIn("文件哈希", app.warning[0].value)
        self.source.load_day.assert_not_called()
