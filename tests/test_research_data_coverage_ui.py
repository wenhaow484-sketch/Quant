"""Date registration and stock-level quality have independent evidence and interactions."""

from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import patch


DOMAINS = {"daily": "日线", "opening_auction": "开盘竞价", "minute_bars": "1 分钟线", "lhb": "龙虎榜"}


def fixture_year(_settings, year):
    def month(number):
        days = [f"{year}-{number:02d}-{n:02d}" for n in (1, 2)]
        return dict(month=number, status="complete", expected=2, received=2, received_dates=days,
                    calendar_dates=days, missing_dates=[], pending_dates=[], future_dates=[])

    return dict(year=year, as_of="合成测试时点", calendar_source="合成测试日历", domains=DOMAINS,
                issues=[], months={key: [month(n) for n in range(1, 13)] for key in DOMAINS})


@skipUnless(find_spec("streamlit"), "需要工作台环境")
class ResearchCoverageUITests(TestCase):
    def test_operations_overview_defers_inventory_calendar_and_stock_queries(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        source = "from ui.warehouse_health import data_assets_overview\ndata_assets_overview(None)"
        with (
            patch.object(ui.data_api, "after_close_report", return_value=None),
            patch.object(ui.data_api, "dataset_inventory", return_value={
                "minute_bars": dict(sessions=1, available=True, first_day="2020-04-01", latest_day="2020-04-01")
            }) as inventory,
            patch.object(ui, "calendar_coverage", side_effect=fixture_year) as calendar,
            patch.object(ui, "_dataset_overview", return_value=None) as profile,
            patch.object(ui, "audit_stock_day") as audit,
        ):
            app = AppTest.from_string(source, default_timeout=25).run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe), 0)
            inventory.assert_not_called()
            calendar.assert_not_called()
            profile.assert_not_called()
            app.button(key="cov_ranges").click().run()
            inventory.assert_called_once_with(None)
            self.assertEqual(app.dataframe[0].value["状态"].tolist(), ["可用"])
            calendar.assert_not_called()
            app.button(key="cov_fields_all").click().run()
            self.assertIn("含义 / 单位", app.dataframe[0].value)
            calendar.assert_not_called()
            app.button(key="cov_calendar").click().run()
            self.assertFalse(app.exception)
            calendar.assert_called()
            self.assertEqual(app.query_params["coverage_domain"], "daily")
            app.button(key="cov_overview").click().run()
            self.assertFalse(app.exception)
            self.assertNotIn("coverage_domain", app.query_params)
            calendar.reset_mock()
            app.button(key="cov_finance_overview").click().run()
            profile.assert_called_with(None, "finance")
            self.assertFalse(app.exception)
            calendar.assert_not_called()
            audit.assert_not_called()

    def test_deep_link_cannot_force_audit_ahead_of_due_time(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        def pending_year(settings, year):
            snapshot = fixture_year(settings, year)
            record = snapshot["months"]["daily"][3]
            record.update(status="pending", received=0, expected=0, received_dates=[],
                          pending_dates=record["calendar_dates"])
            return snapshot

        with patch.object(ui, "calendar_coverage", side_effect=pending_year), \
                patch.object(ui, "audit_stock_day") as query:
            app = AppTest.from_string(
                "from ui.research_data_coverage import render_research_coverage\n"
                "render_research_coverage(None)"
            )
            app.query_params.update(dict(coverage_domain="daily", coverage_day="2020-04-01", coverage_audit="1"))
            app.run(timeout=25)
            self.assertFalse(app.exception)
            query.assert_not_called()

    def test_requested_day_link_opens_only_the_intended_date(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        result = dict(status="unverified", expected=None, accepted=None, suspended=None, pending=None,
                      raw_missing=None, note="名单未取得", source="", details=[])
        with patch.object(ui, "calendar_coverage", side_effect=fixture_year), \
                patch.object(ui, "audit_stock_day", return_value=result) as query:
            app = AppTest.from_string(
                "from ui.research_data_coverage import render_research_coverage\n"
                "render_research_coverage(None)"
            )
            app.query_params.update(dict(coverage_domain="daily", coverage_day="2020-04-01", coverage_audit="1"))
            app.run(timeout=25)
            self.assertFalse(app.exception)
            query.assert_called_once_with(None, "daily", "2020-04-01")
            app.selectbox(key="cov_day_daily_2020_4").set_value("2020-04-02").run()
            self.assertEqual(query.call_count, 1)
            self.assertFalse(app.toggle(key="cov_audit_daily_2020-04-02").value)

    def test_exact_month_and_security_day_include_reason_without_automatic_audit(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        audit = dict(status="incomplete", expected=5, accepted=3, suspended=1, pending=1,
                     raw_missing=1, note="停牌名单已有独立记录", source="核验样本",
                     details=[dict(stock_code="000005.SZ", status="待核", reason="应有行情缺行",
                                   evidence="独立名单原报回执")])
        with patch.object(ui, "calendar_coverage", side_effect=fixture_year), \
                patch.object(ui, "audit_stock_day", return_value=audit) as query:
            app = AppTest.from_string(
                "from ui.research_data_coverage import render_research_coverage\n"
                "render_research_coverage(None)"
            ).run(timeout=25)
            self.assertFalse(app.exception)
            app.selectbox(key="cov_year").set_value(2020).run()
            app.radio(key="cov_half").set_value("下半年").run()
            cell = app.button(key="cov_cell_complete_2020_daily_11")
            self.assertEqual(cell.label, "2/2")
            self.assertTrue(all(not item.proto.help for item in app.button if item.key and
                                item.key.startswith(("cov_profile_", "cov_cell_", "cov_finance_switch"))))
            cell.click().run()
            app.selectbox(key="cov_day_daily_2020_11").set_value("2020-11-01").run()
            query.assert_not_called()
            app.toggle(key="cov_audit_daily_2020-11-01").set_value(True).run()
            query.assert_called_once_with(None, "daily", "2020-11-01")
            self.assertFalse(app.exception)
            self.assertTrue(any("有缺口" in item.value for item in app.warning))
            self.assertEqual(app.dataframe[0].value["stock_code"].tolist(), ["000005.SZ"])
            self.assertEqual(app.dataframe[0].value["evidence"].tolist(), ["独立名单原报回执"])
            app.button(key="cov_cell_complete_2020_lhb_11").click().run()
            self.assertFalse(app.dataframe)
            self.assertEqual(query.call_count, 1)

    def test_profiles_and_details_follow_the_selected_scope(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        def overview(_settings, domain):
            return dict(scope=f"{domain} 全期", facts=[{"label": "已登记", "value": domain}],
                        note="仅作界面测试", source=f"{domain} 清单")

        with patch.object(ui, "calendar_coverage", side_effect=fixture_year), \
                patch.object(ui, "_dataset_overview", side_effect=overview) as profiles, \
                patch.object(ui, "_render_detail") as detail, patch.object(ui, "audit_stock_day") as audit:
            app = AppTest.from_string(
                "from ui.research_data_coverage import render_research_coverage\n"
                "render_research_coverage(None)"
            )
            app.query_params.update(dict(coverage_domain="daily", coverage_day="2020-04-01"))
            app.run(timeout=25)
            self.assertFalse(app.exception)
            profiles.assert_not_called()
            detail.assert_not_called()
            app.button(key="cov_detail_daily_2020-04-01").click().run()
            detail.assert_called_once_with(None, domain="daily", day="2020-04-01")
            app.button(key="cov_profile_daily").click().run()
            app.button(key="cov_back_daily").click().run()
            self.assertEqual(app.selectbox(key="cov_day_daily_2020_4").value, "2020-04-01")
            app.selectbox(key="cov_day_daily_2020_4").set_value("2020-04-02").run()
            self.assertEqual(detail.call_count, 1)
            for domain in DOMAINS:
                app.button(key=f"cov_profile_{domain}").click().run()
                profiles.assert_called_with(None, domain)
                self.assertTrue(any(item.value == f"依据 · {domain} 清单" for item in app.caption))
                self.assertFalse(any(s.key and s.key.startswith("cov_day_") for s in app.selectbox))
            app.button(key="cov_detail_lhb_all").click().run()
            detail.assert_called_with(None, domain="lhb", day=None)
            app.button(key="cov_back_lhb").click().run()
            self.assertEqual(app.selectbox(key="cov_day_lhb_2020_4").value, "2020-04-02")
            self.assertEqual(detail.call_count, 2)
            app.button(key="cov_finance_switch").click().run()
            profiles.assert_called_with(None, "finance")
            app.button(key="cov_detail_finance_all").click().run()
            detail.assert_called_with(None, "finance", None)
            app.button(key="cov_finance_switch").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(detail.call_count, 3)
            audit.assert_not_called()

    def test_global_and_domain_dictionaries_use_their_own_fields(self):
        from streamlit.testing.v1 import AppTest
        from ui import research_data_coverage as ui

        source = ("from ui.research_data_coverage import render_research_coverage\n"
                  "render_research_coverage(None)")
        with patch.object(ui, "calendar_coverage", side_effect=fixture_year), \
                patch.object(ui, "_dataset_overview", return_value=None):
            global_app = AppTest.from_string(source).run(timeout=25)
            global_app.button(key="cov_fields_all").click().run()
            self.assertFalse(global_app.exception)
            self.assertIn("含义 / 单位", global_app.dataframe[0].value)
            self.assertGreater(len(global_app.dataframe[0].value["数据域"].unique()), 1)
            scoped = AppTest.from_string(source)
            scoped.query_params.update(dict(view="overview", coverage_domain="minute_bars"))
            scoped.run(timeout=25)
            self.assertFalse(scoped.pills)
            scoped.button(key="cov_fields_minute_bars").click().run()
            self.assertFalse(scoped.exception)
            frame = scoped.dataframe[0].value
            self.assertEqual(set(frame["数据域"]), {"1 分钟线"})
            self.assertIn("bar_time", set(frame["字段名"]))
