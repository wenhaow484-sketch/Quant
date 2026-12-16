"""四分域包架构、跨盘可移植主注册表、财务单层物化 v10 与四工作区路由单元测试。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core import (
    catalog_registry,
    data,
    data_api,
    financial_canonical,
    infra,
    legacy_campaigns,
    research,
    workbench_api,
)
from quant_core.config import Settings


def _make_settings(root: Path) -> Settings:
    wh = root / "warehouse_v1"
    for name in ("raw", "core", "mart", "state", "reports"):
        (wh / name).mkdir(parents=True, exist_ok=True)
    return Settings(
        config_path=root / "local.toml",
        data_root=root,
        warehouse=wh,
        raw=wh / "raw",
        core=wh / "core",
        mart=wh / "mart",
        state=wh / "state",
        reports=wh / "reports",
        catalog=wh / "catalog.duckdb",
        base_url="https://example.invalid",
    )


class ArchitectureAndWorkbenchTests(unittest.TestCase):
    def test_four_zone_subpackages_export_expected_surfaces(self):
        self.assertTrue(callable(infra.config.load_settings))
        self.assertTrue(callable(infra.locking.exclusive_catalog_lock))
        self.assertTrue(callable(infra.http_guard.validate_https_url))
        from quant_core import catalog_registry
        self.assertTrue(callable(catalog_registry.build_master_registry))
        self.assertTrue(callable(data.data_api.read_financial))
        self.assertTrue(callable(data.data_api.read_auction))
        self.assertTrue(callable(data.financial_canonical.materialize))
        self.assertTrue(callable(research.universe_rules.eligible_universe))
        self.assertTrue(callable(research.research_stats.newey_west_tstat))
        self.assertTrue(callable(research.capacity_portfolio.run_capacity_study))
        legacy_list = legacy_campaigns.list_legacy_modules()
        self.assertGreater(len(legacy_list), 20)
        self.assertTrue(legacy_campaigns.is_legacy_campaign_module("ml_disclosure_v8"))
        self.assertFalse(legacy_campaigns.is_legacy_campaign_module("data_api"))

    def test_portable_views_survive_warehouse_directory_relocation(self):
        with TemporaryDirectory() as tmp:
            old_root = Path(tmp) / "drive_e_warehouse"
            new_root = Path(tmp) / "drive_f_moved_warehouse"
            old_settings = _make_settings(old_root)

            # 在旧目录写入真实 Parquet 并构造一个包含旧盘符绝对路径的 auction_partitions 表
            part_dir = old_settings.core / "stock_opening_auction_v1" / "days"
            part_dir.mkdir(parents=True, exist_ok=True)
            pq_file = part_dir / "2025-05-06.parquet"
            df = pd.DataFrame(
                {
                    "trade_date": ["2025-05-06"],
                    "security_id": ["S1"],
                    "stock_code": ["000001.SZ"],
                    "status": ["traded"],
                    "verification_status": ["verified"],
                    "auction_amount_cny": [1_500_000.0],
                }
            )
            with duckdb.connect() as con:
                con.register("src", df)
                con.execute(f"COPY src TO '{pq_file.as_posix()}' (FORMAT PARQUET)")

            db_path = old_settings.state / "stock_opening_auction_v1.duckdb"
            with duckdb.connect(str(db_path)) as con:
                con.execute("CREATE TABLE auction_partitions (trade_date VARCHAR, data_path VARCHAR)")
                con.execute("INSERT INTO auction_partitions VALUES (?, ?)", ["2025-05-06", pq_file.as_posix()])

            # 同时放一个历史月度库以验证 audit_state_duckdbs 的分组盘点
            (old_settings.state / "market_2025_05.duckdb").write_bytes(b"legacy")

            # 模拟仓库整体迁移到新目录并删除旧目录
            shutil.copytree(old_root, new_root)
            shutil.rmtree(old_root)
            new_settings = _make_settings(new_root)

            audit = catalog_registry.audit_state_duckdbs(new_settings)
            self.assertIn("opening_auction", audit["active_domains"])
            self.assertEqual(audit["legacy_groups"]["legacy_monthly_market"]["count"], 1)

            # 相对路径可移植视图无需改写原库，直接在新目录正常读出全部行
            with catalog_registry.open_portable_views(new_settings, domain="opening_auction") as con:
                rows = con.execute(
                    "SELECT stock_code, auction_amount_cny FROM auction_base_daily"
                ).fetchall()
            self.assertEqual(rows, [("000001.SZ", 1_500_000.0)])

    def test_financial_canonical_v10_materializes_and_accelerates_data_api(self):
        with TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            synth = pd.DataFrame(
                {
                    "security_id": ["S1", "S2"],
                    "stock_code": ["000001.SZ", "600000.SH"],
                    "trade_date": ["2025-06-03", "2025-06-03"],
                    "vendor_log_market_cap": [23.1, 24.5],
                    "ordinary_book_to_vendor_market_cap": [0.85, 1.10],
                    "parent_earnings_yield_ttm": [0.06, 0.09],
                    "parent_roe_ttm": [0.11, 0.14],
                }
            )
            # 在沙箱仓库构造最小上游 target_recovery_v1 清单指针以完整测试物化闭环
            months_doc = {"2025-06": {"path": "mart/dummy/2025-06.parquet", "sha256": "a" * 64}}
            months_ref = financial_canonical.write_object(settings, settings.mart / "target_recovery_v1", months_doc)
            panel_doc = {"outputs": {"months": months_ref}}
            panel_ref = financial_canonical.write_object(settings, settings.mart / "target_recovery_v1", panel_doc)
            fake_pin_dir = Path(tmp) / "fake_proj"
            (fake_pin_dir / "config").mkdir(parents=True, exist_ok=True)
            (fake_pin_dir / "config" / "target_recovery_release_v1.json").write_text(
                json.dumps({"published": True, "panel": panel_ref}), encoding="utf-8"
            )

            with (
                patch.object(financial_canonical, "PROJECT_ROOT", fake_pin_dir),
                patch("quant_core.target_recovery_panel.load_month", return_value=synth.copy()) as mock_legacy,
            ):
                release = financial_canonical.materialize(settings, months=["2025-06"])
                self.assertEqual(release["kind"], financial_canonical.KIND)
                self.assertIn("2025-06", release["months"])
                self.assertEqual(mock_legacy.call_count, 1)

                # 物化完成后，data_api.read_financial(..., version='latest') 必须自动走单层快路径
                mock_legacy.reset_mock()
                loaded = data_api.read_financial(settings, month="2025-06", version="latest")
                self.assertEqual(mock_legacy.call_count, 0)
                self.assertEqual(loaded.attrs.get("dataset"), financial_canonical.KIND)
                self.assertEqual(len(loaded), 2)
                self.assertAlmostEqual(float(loaded.iloc[0]["parent_earnings_yield_ttm"]), 0.06)

                frozen = data_api.freeze_snapshot(settings, domains=["financial_pit"])
                changed = financial_canonical.write_object(settings,settings.mart / "target_recovery_v1",
                                                          dict(panel_doc, revision="unrelated"))
                (fake_pin_dir / "config" / "target_recovery_release_v1.json").write_text(
                    json.dumps({"published":True,"panel":changed}),encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"上游"):
                    data_api.read_financial(settings,month="2025-06")
                pd.testing.assert_frame_equal(loaded,data_api.read_financial(settings,month="2025-06",snapshot=frozen))
                with self.assertRaises(ValueError):
                    data_api.read_financial(settings,month="2025-06",snapshot=frozen,version="v9")
                data_api.read_financial(settings,month="2025-06",version="target_recovery_v1")
                mock_legacy.assert_called_once()

            health = workbench_api.workspace_health_summary(settings)
            self.assertTrue(health["financial_canonical_v10"]["materialized"])
            self.assertEqual(health["financial_canonical_v10"]["month_count"], 1)

    def test_workbench_api_queries_and_health_summary(self):
        with TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            pq = settings.reports / "sample.parquet"
            df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
            with duckdb.connect() as con:
                con.register("src", df)
                con.execute(f"COPY src TO '{pq.as_posix()}' (FORMAT PARQUET)")
            out = workbench_api.query_parquet(pq, where="WHERE a = ?", params=[2])
            self.assertEqual(out["b"].tolist(), ["y"])
            health = workbench_api.workspace_health_summary(settings)
            self.assertIn("registry", health)
            self.assertFalse(health["has_capacity_study"])

            # 同一仓库健康巡检命中进程缓存，force_refresh=True 强制重算
            cached_health = workbench_api.workspace_health_summary(settings)
            self.assertIs(cached_health, health)
            refreshed_health = workbench_api.workspace_health_summary(settings, force_refresh=True)
            self.assertIsNot(refreshed_health, health)

            # 无开盘集合竞价库时返回 available=False；建库后精确统计核准分布
            empty_auc = workbench_api.auction_verification_summary(settings)
            self.assertFalse(empty_auc["available"])

            auc_db = settings.state / "stock_opening_auction_v1.duckdb"
            with duckdb.connect(str(auc_db)) as con:
                con.execute(
                    """CREATE VIEW opening_auction_daily AS
                       SELECT '2026-11-30' AS trade_date, '000001.SZ' AS stock_code, 'verified' AS verification_status, 'traded' AS status
                       UNION ALL
                       SELECT '2026-11-30', '000002.SZ', 'verified', 'no_trade'
                       UNION ALL
                       SELECT '2026-11-30', '000003.SZ', 'unavailable', 'suspended_missing_auction'"""
                )
            auc_summary = workbench_api.auction_verification_summary(settings)
            self.assertTrue(auc_summary["available"])
            self.assertEqual(auc_summary["totals"]["days"], 1)
            self.assertEqual(auc_summary["totals"]["verified_traded"], 1)
            self.assertEqual(auc_summary["totals"]["verified_no_trade"], 1)
            self.assertEqual(auc_summary["totals"]["screen_unverified"], 0)
            self.assertEqual(auc_summary["totals"]["unavailable"], 1)
            self.assertEqual(auc_summary["totals"]["total_rows"], 3)

            # 元数据快路径无 auction_partitions 表时透明回退并给出正确合计
            part_summary = workbench_api.auction_partition_summary(settings)
            self.assertTrue(part_summary["available"])
            self.assertEqual(part_summary["totals"]["verified_traded"], 1)
            self.assertEqual(part_summary["totals"]["verified_no_trade"], 1)
            self.assertEqual(part_summary["totals"]["flagged"], 1)

            # 构造 auction_partitions 元数据表验证月度趋势聚合与缓存
            with duckdb.connect(str(auc_db)) as con:
                con.execute(
                    """CREATE TABLE auction_partitions (
                           trade_date DATE, version VARCHAR, manifest_path VARCHAR,
                           manifest_sha256 VARCHAR, data_path VARCHAR,
                           expected BIGINT, traded BIGINT, no_trade BIGINT, flagged BIGINT
                       )"""
                )
                con.execute(
                    "INSERT INTO auction_partitions VALUES ('2026-10-30', 'v1', '', '', '', 5000, 4900, 80, 20)"
                )
                con.execute(
                    "INSERT INTO auction_partitions VALUES ('2026-11-30', 'v1', '', '', '', 5100, 5020, 70, 10)"
                )
            monthly = workbench_api.auction_monthly_series(settings)
            self.assertEqual([m["month"] for m in monthly], ["2026-10", "2026-11"])
            self.assertEqual(monthly[0]["verified_traded"], 4900)
            self.assertAlmostEqual(monthly[0]["verified_ratio"], 4980 / 5000, places=5)

    @unittest.skipIf(importlib.util.find_spec("streamlit") is None, "需要安装 streamlit 工作台依赖")
    def test_four_workspace_ui_routing_and_components(self):
        from ui.components import stock_code, value_label
        from ui.report_layout import PAGE_KEYS, PAGES, normalize_page

        self.assertEqual(PAGES, ("今日决策", "因子研究", "实验与回测", "数据与运维"))
        self.assertEqual(set(PAGE_KEYS), set(PAGES))
        self.assertEqual(normalize_page("数据质量"), "数据与运维")
        self.assertEqual(normalize_page("因子库"), "因子研究")
        self.assertEqual(normalize_page("因子库", view="closing-picks"), "今日决策")
        self.assertEqual(normalize_page("研究实验"), "实验与回测")
        self.assertEqual(normalize_page("未知页面"), "今日决策")

        self.assertEqual(stock_code(" 600519.sh "), "600519.SH")
        with self.assertRaises(ValueError):
            stock_code("600519")
        self.assertEqual(value_label("status", "simulated"), "已模拟成交")
        self.assertEqual(value_label("status", "auction_capacity_zero"), "竞价可用容量不足一手")

        import ui.auction_quality
        import ui.capacity_view
        import ui.data_fields
        import ui.navigation
        import ui.report_quality
        import ui.today_workspace
        import ui.warehouse_health
        from quant_core.strategy_registry import load_strategies, partition_strategies

        self.assertTrue(callable(ui.auction_quality.auction_quality_view))
        self.assertTrue(callable(ui.capacity_view.capacity_study_view))
        self.assertTrue(callable(ui.today_workspace.today_page))
        self.assertTrue(callable(ui.warehouse_health.data_assets_overview))
        self.assertTrue(callable(ui.warehouse_health.show_inventory))
        self.assertTrue(callable(ui.report_quality.library_page))

        # 数据与运维单入口，同时兼容五类原专题书签。
        self.assertNotIn("盘后选股", tuple(ui.navigation.FACTOR_VIEWS.values()))
        self.assertEqual(tuple(ui.navigation.FACTOR_VIEWS.values()), ("单因子准入", "行情因子与公式", "财务与冻结因子目录"))
        self.assertEqual(set(ui.warehouse_health.LEGACY_DOMAIN_LINKS.values()),
                         {"daily", "opening_auction", "minute_bars", "lhb", "finance"})

        # 交互式字段字典直接驱动自 quant_core.schemas，按关键词可精准过滤
        auc_cols = ui.data_fields.schema_catalog_rows("opening_auction_daily", query="auction")
        self.assertGreaterEqual(len(auc_cols), 3)
        self.assertEqual({row["字段名"] for row in auc_cols},
                         {"auction_amount_cny", "auction_price", "auction_volume_shares", "status"})
        self.assertTrue(all("auction" in " ".join(row.values()).casefold() for row in auc_cols))
        volume = ui.data_fields.schema_catalog_rows("opening_auction_daily", query="成交量")
        self.assertEqual([row["字段名"] for row in volume], ["auction_volume_shares"])

        # 资产总览表完整区分「历史日线整月归档」与「盘后当月逐日增量」，并展示财务月份范围
        overview_rows = ui.warehouse_health.dataset_overview_rows(
            {
                "ths_indices": {"available": True, "first_day": "2021-01-04", "latest_day": "2026-10-30"},
                "historical_daily": {
                    "available": True,
                    "months": 178,
                    "core_months": 179,
                    "first_month": "2012-01",
                    "latest_month": "2026-10",
                    "reader": "market_factor_store.current_market",
                },
                "closing_daily": {
                    "available": True,
                    "sessions": 21,
                    "first_day": "2026-11-02",
                    "latest_day": "2026-11-30",
                    "reader": "data_api.read_closing_day",
                },
                "financial_pit": {
                    "available": True,
                    "latest_version": "target_recovery_v1",
                    "months": 70,
                    "first_month": "2021-01",
                    "latest_month": "2026-10",
                    "reader": "data_api.read_financial",
                },
                "early_financial": {
                    "available": True,
                    "months": 108,
                    "first_month": "2012-01",
                    "latest_month": "2020-12",
                    "reader": "early_financial_live.current",
                },
            }
        )
        by_domain = {r["数据域"]: r["覆盖范围"] for r in overview_rows}
        self.assertEqual(by_domain["同花顺指数与板块"], "2021-01-04 至 2026-10-30")
        self.assertIn("2012-01 至 2026-10（178 月", by_domain["历史日线行情与标签（整月归档）"])
        self.assertIn("接续 2026-10 整月归档", by_domain["盘后日线与估值（当月逐日增量）"])
        self.assertIn("2021-01 至 2026-10（70 月 · target_recovery_v1）", by_domain["PIT 财务与估值特征（主区）"])
        self.assertIn("2012-01 至 2020-12（108 月）", by_domain["早期财务三表底稿与市值（历史回补）"])

        # 验证 .streamlit/config.toml 已启用热重载并排除 .tmp/.git
        import tomllib
        from quant_core.config import PROJECT_ROOT

        st_cfg = tomllib.loads((PROJECT_ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(st_cfg["server"]["fileWatcherType"], "auto")
        self.assertTrue(st_cfg["server"]["runOnSave"])
        self.assertIn(".tmp", st_cfg["server"]["folderWatchBlacklist"])

        # 桌面启动使用隔离解释器。重复刷新仍须监控数据门面，并保留其他模块路径。
        import os
        import runpy
        from streamlit.file_util import file_in_pythonpath

        with patch.dict(os.environ, {"PYTHONPATH": str(PROJECT_ROOT / "tests")}):
            for _ in range(2):
                runpy.run_path(str(PROJECT_ROOT / "ui" / "app.py"))
                self.assertTrue(file_in_pythonpath(str(PROJECT_ROOT / "src/quant_core/data_api.py")))
                self.assertEqual(os.environ["PYTHONPATH"].split(os.pathsep),
                                 [str(PROJECT_ROOT / "src"), str(PROJECT_ROOT / "tests")])

        # 验证「数据与运维」三组交互式 Plotly 动态图表正确生成（若环境装有 plotly）
        if importlib.util.find_spec("plotly") is not None:
            from ui.data_ops_charts import (
                build_asset_timeline_figure,
                build_auction_monthly_figure,
                build_storage_distribution_figure,
            )

            tl_fig = build_asset_timeline_figure(
                {
                    "historical_daily": {
                        "available": True,
                        "months": 178,
                        "first_month": "2012-01",
                        "latest_month": "2026-10",
                        "reader": "market_factor_store.current_market",
                    },
                    "closing_daily": {
                        "available": True,
                        "sessions": 21,
                        "first_day": "2026-11-02",
                        "latest_day": "2026-11-30",
                        "reader": "data_api.read_closing_day",
                    },
                }
            )
            self.assertIsNotNone(tl_fig)
            self.assertEqual(len(tl_fig.data), 2)

            st_fig = build_storage_distribution_figure(
                {
                    "active_domains": {"opening_auction": {"size_bytes": 10 * 1024 * 1024}},
                    "legacy_groups": {"legacy_monthly_market": {"count": 100, "size_bytes": 500 * 1024 * 1024}},
                }
            )
            self.assertIsNotNone(st_fig)
            self.assertEqual(len(st_fig.data), 1)

            auc_fig = build_auction_monthly_figure(
                [
                    {
                        "month": "2026-10",
                        "days": 18,
                        "verified_traded": 88000,
                        "verified_no_trade": 1500,
                        "flagged": 200,
                        "total_rows": 89700,
                        "verified_ratio": 89500 / 89700,
                    },
                    {
                        "month": "2026-11",
                        "days": 21,
                        "verified_traded": 105000,
                        "verified_no_trade": 1600,
                        "flagged": 180,
                        "total_rows": 106780,
                        "verified_ratio": 106600 / 106780,
                    },
                ]
            )
            self.assertIsNotNone(auc_fig)
            self.assertEqual(len(auc_fig.data), 4)

        # 策略注册表：低成交金额保留运行中，五因子前瞻已标为暂停且折叠归档
        specs = load_strategies()
        grouped = partition_strategies(specs)
        self.assertEqual([s.id for s in grouped["active"]], ["low_amount_closing_v1"])
        self.assertEqual([s.id for s in grouped["inactive"]], ["forward_selection_v1"])
        self.assertEqual(grouped["inactive"][0].status, "paused")

        # 默认进入「今日决策」停留在策略总览卡片页（selected=None），点击卡片或显式 ID 才进详情
        self.assertIsNone(ui.today_workspace.resolve_selected_strategy(specs, None))
        self.assertIsNone(ui.today_workspace.resolve_selected_strategy(specs, "unknown_id"))
        picked = ui.today_workspace.resolve_selected_strategy(specs, "low_amount_closing_v1")
        self.assertIsNotNone(picked)
        self.assertEqual(picked.view_kind, "closing_picks")

        # 轻量顶部状态条正确汇总最新日期并提示异常
        line_ok, has_gap = ui.today_workspace.compact_data_status_line(
            {
                "registry": {
                    "datasets": {
                        "closing_daily": {"available": True, "latest_day": "2026-11-30"},
                        "opening_auction": {"available": True, "latest_day": "2026-11-30", "sessions": 1674},
                        "minute_bars": {"available": True, "latest_day": "2026-11-27", "sessions": 522},
                    }
                }
            }
        )
        self.assertTrue(has_gap)
        self.assertIn("分钟落后于日线", line_ok)
        self.assertIn("2026-11-30", line_ok)
        self.assertIn("数据与运维", line_ok)

        # 首页前瞻汇总不得将未来待到期计划日 2026-12-17 展示为“最近准时提交信号日”
        fake_report = {
            "expected": 21,
            "counts": {"on_time": 2, "missing": 7},
            "shadow": {"days": 2},
            "days": [
                {"signal": "2026-11-20", "scope": "registered", "state": "on_time"},
                {"signal": "2026-11-23", "scope": "registered", "state": "on_time"},
                {"signal": "2026-11-24", "scope": "registered", "state": "missing"},
                {"signal": "2026-12-03", "scope": "registered", "state": "pending"},
                {"signal": "2026-12-17", "scope": "registered", "state": "pending"},
            ],
        }
        summary = ui.today_workspace.summarize_forward_report(fake_report)
        self.assertEqual(summary["latest_submitted"], "2026-11-23")
        self.assertEqual(summary["next_planned"], "2026-12-03")
        self.assertEqual(summary["due_days"], 9)
        self.assertEqual(summary["on_time"], 2)


if __name__ == "__main__":
    unittest.main()
