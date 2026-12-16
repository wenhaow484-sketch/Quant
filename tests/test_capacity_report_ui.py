"""Published capacity evidence in the workbench and its cached homepage summary."""
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from quant_core.capacity_portfolio import STUDY_KIND
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.workbench_api import workspace_health_summary


class CapacityReportUITests(TestCase):
    def setUp(self):
        scratch = PROJECT_ROOT / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.tmp = TemporaryDirectory(prefix="c", dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {"QUANT_DATA_ROOT": str(root)}))
        self.config = root / "settings.toml"
        self.config.write_text('[paths]\ndata_root=' + json.dumps(root.as_posix()), encoding="utf-8")
        self.settings = load_settings(self.config)
        self.folder = self.settings.reports / STUDY_KIND
        self.folder.mkdir(parents=True)

    def publish(self, **fields):
        report = {"kind": STUDY_KIND, "window": "2026-10", "generated_at": "2026-12-02", **fields}
        ref = write_object(self.settings, self.folder / "releases", report)
        update_pointer(self.folder / "current.json", ref)

    def test_health_follows_replacement_even_if_pointer_size_and_time_match(self):
        self.assertFalse(workspace_health_summary(self.settings)["has_capacity_study"])
        self.publish(window="2026-09")
        first = workspace_health_summary(self.settings)
        self.assertTrue(first["has_capacity_study"])
        self.assertEqual(first["capacity_window"], "2026-09")
        pointer = self.folder / "current.json"
        old = pointer.stat()
        self.publish(window="2026-10")
        os.utime(pointer, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(pointer.stat().st_size, old.st_size)
        self.assertEqual(workspace_health_summary(self.settings)["capacity_window"], "2026-10")

    @skipUnless(importlib.util.find_spec("streamlit"), "工作台页面测试需要 Streamlit")
    def test_published_comparisons_financing_and_legacy_evidence(self):
        from streamlit.testing.v1 import AppTest

        account = dict(label="低成交额 Top4", net_return=.02, annualized_return=.01, max_drawdown=-.08,
                       sharpe=.3, mean_cash_weight=.9, mean_positions=1., gross_turnover_x=.4,
                       fills_over_1pct_day=0, filled_orders=3, fills_over_100pct_day=0, end_stress_equity=1000.,
                       capacity_realism="TRADABLE", blocked_orders=7, total_costs_cny=5.)
        accounts = [dict(account, name="top4_50k", initial_cash=50_000.),
                    dict(account, name="top4_1m", initial_cash=1_000_000.)]
        ref = {"path": "reports/inputs/sample.json", "sha256": "f" * 64}
        self.publish(portfolios=accounts, comparisons=[
            dict(positions=30, initial_cash=1_000_000., strategy_net_return=.06, benchmark_net_return=.04, excess_return=.02),
            dict(positions=50, initial_cash=1_000_000., strategy_net_return=.01, benchmark_net_return=.02, excess_return=-.01),
        ], inputs=ref, implementation={"sample.py": "a" * 64})
        source = ("from quant_core.config import load_settings\nfrom ui.capacity_view import capacity_study_view\n"
                  f"capacity_study_view(load_settings({str(self.config)!r}))")
        app = AppTest.from_string(source).run()
        self.assertFalse(app.exception)
        evidence = "".join(e.value for e in app.get("html"))
        self.assertIn("2026-10", evidence)
        self.assertIn("常规成交占比内", evidence)
        self.assertIn("随机组合", evidence)
        self.assertEqual(len(app.dataframe), 1)
        comparisons = app.dataframe[0].value
        self.assertEqual(comparisons["持股数"].tolist(), [30, 50])
        self.assertEqual(comparisons["净收益差（百分点）"].tolist(), [2., -1.])
        app.radio(key="capacity_panel").set_value("资金与成交").run()
        self.assertEqual(app.dataframe[0].value["初始资金（元）"].tolist(), [50_000., 1_000_000.])
        self.assertEqual(app.dataframe[0].value["未成交订单"].tolist(), [7, 7])
        app.radio(key="capacity_panel").set_value("版本与口径").run()
        self.assertTrue(any(ref["sha256"] in c.value for c in app.caption))
        self.assertEqual(app.dataframe[0].value["SHA-256"].tolist(), ["a" * 64])

        self.publish(portfolios=[dict(account, name="legacy")])
        app.run()
        self.assertFalse(app.exception)
        self.assertTrue(any("未登记完整的输入指纹" in c.value for c in app.caption))
        self.assertTrue(any("未登记同规模" in c.value for c in app.caption))
