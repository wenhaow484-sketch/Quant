"""Opt-in acceptance on the real frozen warehouse. This test never publishes artifacts."""
from datetime import date
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase, skipUnless
from unittest.mock import patch
import socket

import pandas as pd

from quant_core.config import load_settings
from ui import backtest as bt
from ui.data import Catalog, Reader, Ref, Research
from ui.research_views import monthly_quality, sample_volatility, stock_events, topn_repeats, topn_sample
from ui.workspace import Workspace


@skipUnless(os.getenv("QUANT_WORKBENCH_REAL_TEST") == "1", "explicit opt-in for the local frozen warehouse")
class RealWorkbenchTests(TestCase):
    @classmethod
    def setUpClass(cls):
        settings = load_settings()
        catalog = Catalog(Reader(settings.warehouse))
        model = next(iter(catalog.models))
        review = catalog.compatible(catalog.reviews, "source", model)[0]
        attribution = catalog.compatible(catalog.attributions, "review", review)[0]
        audit = catalog.compatible(catalog.audits, "acceptance", Ref.parse(catalog.models[model]["acceptance"]))[0]
        cls.research = Research(catalog, model, review, audit, attribution)

    def test_real_research_chain_offline(self):
        research = self.research
        start, end, cycle = date(2025, 3, 1), date(2025, 3, 31), date(2025, 3, 11)
        with patch("socket.socket.connect", side_effect=AssertionError("unexpected network connection")), \
             patch("socket.socket.connect_ex", side_effect=AssertionError("unexpected network connection")):
            self.assertEqual(len(monthly_quality(research)), 70)
            bars = research.stock_history("600811.SH", start, end)
            self.assertTrue(bars.close.notna().any())
            self.assertTrue(bars.mom_20.notna().any())
            self.assertTrue(bars.label_open_post_20.notna().any())
            self.assertFalse(research.stock_ranks("600811.SH", start, end).empty)
            events = stock_events(research, "300114.SZ")
            self.assertTrue(events.security.str.contains("302132.SZ", regex=False).any())
            sample = sample_volatility(research, topn_sample(research, "Top4", start, end), "2025-03")
            self.assertTrue(sample.realized_vol.notna().all())
            repeats = topn_repeats(research, "Top4", start, end, "600811.SH", 0, 100)
            self.assertEqual(repeats.stock_code.tolist(), ["600811.SH"])

            scenario, phase = "base", 0
            all_stats = bt.phase_stats(research, ["xgb", "reversal"], scenario)
            self.assertEqual(set(all_stats.phase), set(range(21)))
            self.assertEqual(len(all_stats), 42)
            nav = bt.nav(research, ["xgb", "reversal"], scenario, phase, start, end)
            bounds = bt.nav_bounds(research, ["xgb", "reversal"], scenario)
            self.assertEqual(bounds["last"].date(), date(2026, 10, 30))
            self.assertEqual(set(nav.strategy), {"xgb", "reversal"})
            self.assertFalse(nav[nav.strategy == "xgb"].nav.reset_index(drop=True).equals(
                nav[nav.strategy == "reversal"].nav.reset_index(drop=True)))
            result = bt.lots(research, ["xgb"], phase, start, end, cycle=cycle)
            self.assertEqual(set(result.stock_code), {"600811.SH", "688205.SH", "300548.SZ", "688800.SH"})
            self.assertAlmostEqual(result.net_pnl.sum(), -390900, delta=100)
            locked = result[result.stock_code == "600811.SH"].iloc[0]
            self.assertEqual(locked.outcome, "delisted_recovery_unknown")
            self.assertTrue(pd.isna(locked.sale_date))
            self.assertTrue(pd.isna(locked.recovered_value))
            self.assertGreater(locked.terminal_mark, 0)
            ledger = bt.trade_orders(research, locked)
            for status in ("at_or_near_down_limit", "suspended", "confirmed_delisted_recovery_unknown"):
                self.assertIn(status, set(ledger.official_status))
            row = nav[(nav.strategy == "xgb") & nav.date.dt.date.eq(cycle)].iloc[0]
            holdings = bt.day_records(research, "holdings", "xgb", scenario, phase,
                                      [row.previous_date.date(), cycle])
            orders = bt.day_records(research, "orders", "xgb", scenario, phase, [cycle])
            marked = holdings[holdings.date.dt.date.eq(cycle)].value.sum()
            prior_equity = nav[(nav.strategy == "xgb") & (nav.date == row.previous_date)].equity.iloc[0]
            self.assertAlmostEqual(row.equity, row.cash + marked, places=6)
            self.assertAlmostEqual(row.equity - prior_equity,
                                   bt.day_contributions(holdings, orders, cycle).contribution.sum(), places=6)
            full = bt.lots(research, ["xgb"], phase, research.start, research.end)
            terminal = bt.nav(research, ["xgb"], scenario, phase, research.start, research.end).iloc[-1]
            self.assertAlmostEqual(terminal.equity - research.review["initial_cash"], full.net_pnl.sum(), places=6)
            for ref in self.research.used:
                research.reader.verify(ref)

    def test_streamlit_pages_filters_and_workspace(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory), load_settings().data_root)
            with patch("ui.workspace.Workspace", return_value=workspace):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "ui/app.py"),
                                        default_timeout=60).run()

                def button(label):
                    return next(item for item in app.button if item.label == label)

                def input_field(label):
                    return next(item for item in app.text_input if item.label == label)

                def page(label):
                    app.radio(key="widget_page").set_value(label).run()
                    self.assertEqual(app.header[0].value, label)
                    self.assertFalse(app.exception or app.error)

                self.assertEqual(app.header[0].value, "研究总览")
                button("查看证券身份警报").click().run()
                self.assertEqual(app.header[0].value, "数据质量中心")
                app.selectbox(key="widget_quality_month").set_value("2025-02").run()
                app.text_input(key="widget_quality_stock").set_value("300114.SZ").run()
                button("打开 300114.SZ 个股诊断").click().run()
                self.assertEqual(app.text_input(key="widget_stock").value, "300114.SZ")
                button("记录该股票的研究备注").click().run()
                input_field("名称").set_value("自动化备注")
                app.text_area[0].set_value("检查已生效的证券代码")
                button("保存记录").click().run()
                note = workspace.list("note")[0]
                self.assertEqual(note["payload"]["target"]["id"], "300114.SZ")
                app.selectbox(key="record_note").set_value(note["id"]).run()
                input_field("名称").set_value("已更新")
                button("保存记录").click().run()
                self.assertEqual(workspace.list("note")[0]["name"], "已更新")
                app.checkbox[0].check().run()
                button("删除记录").click().run()
                self.assertFalse(workspace.list("note"))

                page("模型研究中心")
                app.selectbox(key="widget_tier").set_value("Top20").run()
                saved_attribution = app.selectbox(key="widget_attribution_version").value
                input_field("视图名称").set_value("排名研究")
                button("保存当前视图").click().run()
                view = workspace.list("view")[0]
                page("策略回测实验室")
                app.date_input(key="widget_dates").set_value((date(2025, 3, 1), date(2025, 3, 31))).run()
                button("查看 2025-03-11 调仓").click().run()
                self.assertEqual(app.date_input(key="widget_cycle").value, date(2025, 3, 11))
                app.selectbox(key="widget_phase").set_value("all").run()
                self.assertEqual(app.selectbox(key="widget_phase").value, "all")
                self.assertTrue(any(item.label == "相位汇总 · 原冻结完整区间" for item in app.expander))
                app.selectbox(key="widget_phase").set_value(0).run()
                app.number_input(key="widget_top_n").set_value(10).run()
                self.assertTrue(any("暂无已保存回测结果" in item.value for item in app.warning))
                self.assertFalse(app.get("plotly_chart"))
                button("将参数带入实验草稿").click().run()
                input_field("名称").set_value("Top10 草稿")
                button("保存记录").click().run()
                self.assertEqual(workspace.list("draft")[0]["payload"]["top_n"], 10)
                app.radio(key="widget_record_kind").set_value("view").run()
                app.selectbox(key="record_view").set_value(view["id"]).run()
                button("恢复此视图").click().run()
                self.assertEqual(app.header[0].value, "模型研究中心")
                self.assertEqual(app.selectbox(key="widget_tier").value, "Top20")
                self.assertEqual(app.selectbox(key="widget_attribution_version").value, saved_attribution)
                app.selectbox(key="widget_tier").set_value("Top50").run()
                button("更新已恢复的视图「排名研究」").click().run()
                self.assertEqual(workspace.list("view")[0]["payload"]["tier"], "Top50")
                button("打开该模型的冻结回测").click().run()
                self.assertEqual(app.header[0].value, "策略回测实验室")
                self.assertFalse(app.exception or app.error)

    def test_display_modes_keep_same_results_versions_and_exports(self):
        from streamlit.testing.v1 import AppTest
        from ui.components import PAGES
        from ui.presentation import export_csv
        from ui.research_views import topn_population

        # Windows AppTest needs a loopback socketpair; every external connection is forbidden.
        connect = socket.socket.connect
        connect_ex = socket.socket.connect_ex

        def local_only(original):
            def checked(sock, address):
                self.assertIsInstance(address, tuple)
                self.assertIn(address[0], ("127.0.0.1", "::1", "localhost"))
                return original(sock, address)
            return checked

        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory), load_settings().data_root)
            with patch("ui.workspace.Workspace", return_value=workspace), \
                 patch("socket.socket.connect", local_only(connect)), \
                 patch("socket.socket.connect_ex", local_only(connect_ex)):
                app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "ui/app.py"), default_timeout=60).run()
                pages = [(page, "行情与特征") for page in PAGES]
                pages += [(PAGES[4], section) for section in ("预测", "模拟交易", "证券事件")]
                for page, section in pages:
                    with self.subTest(page=page, section=section):
                        app.session_state["research_context"].update(page=page, mode="simple", stock="600811.SH",
                                                                      stock_section=section)
                        app.run()
                        self.assertFalse(app.error or app.exception)
                        metrics = [(item.label, item.value) for item in app.metric]
                        tables = [item.value.copy(deep=True) for item in app.dataframe]
                        plots = [json.loads(item.proto.spec) for item in app.get("plotly_chart")]
                        versions = {key: value for key, value in app.session_state["research_context"].items()
                                    if key.endswith("_version")}
                        app.radio(key="widget_mode").set_value("professional").run()
                        self.assertFalse(app.error or app.exception)
                        self.assertEqual(metrics, [(item.label, item.value) for item in app.metric])
                        self.assertEqual(plots, [json.loads(item.proto.spec) for item in app.get("plotly_chart")])
                        self.assertEqual(len(tables), len(app.dataframe))
                        for before, after in zip(tables, app.dataframe):
                            pd.testing.assert_frame_equal(before, after.value)
                            self.assertEqual(export_csv(before, versions), export_csv(after.value, versions))
                        self.assertEqual(versions, {key: value for key, value in app.session_state["research_context"].items()
                                                   if key.endswith("_version")})
                # Column-based multiselects must retain user choices across reruns.
                app.radio(key="widget_page").set_value(PAGES[3]).run()
                app.multiselect(key="widget_compare").set_value(["reversal", "momentum"]).run()
                app.selectbox(key="widget_phase").set_value(1).run()
                self.assertEqual(app.multiselect(key="widget_compare").value, ["reversal", "momentum"])
                self.assertFalse(app.error or app.exception)
                day = date(2025, 3, 11)
                population = topn_population(self.research, "Top4", day, day).iloc[0]
                sampled = topn_sample(self.research, "Top4", day, day)
                self.assertEqual(population.selected, len(sampled))
                self.assertEqual(population.observed, sampled.label_open_post_20.count())
