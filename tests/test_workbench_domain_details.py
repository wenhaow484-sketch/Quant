"""Drill-downs keep the selected date, including a missing release or an older archive."""
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pandas as pd


@skipUnless(find_spec("streamlit"), "需要工作台环境")
class DomainDetailsTests(TestCase):
    @staticmethod
    def render(domain, day):
        from streamlit.testing.v1 import AppTest

        return AppTest.from_string(
            f"from ui.data_domain_details import render_domain_detail\n"
            f"render_domain_detail(None, {domain!r}, {day!r})"
        ).run(timeout=25)

    def test_minute_does_not_fall_back_to_same_day_auction(self):
        day = "2026-11-30"
        with patch("ui.minute_quality.partitions", return_value=[]) as lookup, \
             patch("ui.minute_quality.auction_releases", return_value={day: {}}), \
             patch("ui.minute_quality.PublicationReader"), patch("ui.minute_quality._minute_day") as detail:
            app = self.render("minute_bars", day)
        self.assertFalse(app.exception)
        self.assertIn(day, app.info[0].value)
        lookup.assert_called_once_with(None, day, day)
        detail.assert_not_called()

    def test_auction_only_reads_the_selected_day(self):
        day = "2026-11-27"
        with patch("ui.auction_quality.auction_release_days", return_value=["2026-11-30", day]), \
             patch("ui.auction_quality.read_auction", return_value=pd.DataFrame()) as read:
            app = self.render("opening_auction", day)
            self.assertFalse(app.exception)
            read.assert_called_once_with(None, day_from=day, day_to=day, stock_code=None, verified_only=True, limit=200)
            read.reset_mock()
            missing = self.render("opening_auction", "2026-12-01")
            self.assertIn("2026-12-01", missing.info[0].value)
            read.assert_not_called()

    def test_dated_daily_detail_can_read_an_archived_stock(self):
        day = "2012-01-04"
        month = {"calendar": [day], "data": {"path": "archive", "sha256": "test-digest"}}
        archive = pd.DataFrame([
            {"trade_date": "2012-01-03", "stock_code": "000002.SZ", "close": 20.0},
            {"trade_date": day, "stock_code": "000001.SZ", "close": 10.25},
        ])
        with patch("quant_core.closing_update.latest", return_value={"dates": ["2026-11-27"]}), \
             patch("quant_core.closing_update.load_day") as recent, \
             patch("quant_core.market_factor_store.current_market", return_value=(None, {"months": {"2012-01": month}})), \
             patch("quant_core.published_experiments.PublicationReader") as reader, \
             patch("quant_core.data_api.read_pinned_parquet", return_value=archive) as read:
            app = self.render("daily", day)
            self.assertFalse(app.exception)
            self.assertIn("1 条证券记录", app.caption[0].value)
            app.radio(key="closing_scope").set_value("全部证券").run()
            body = "".join(node.value for node in app.get("html"))
            self.assertIn("000001.SZ", body)
            self.assertIn("10.25", body)
            self.assertNotIn("000002.SZ", body)
            reader.return_value.file.assert_called_with(month["data"])
            read.assert_called()
            recent.assert_not_called()
