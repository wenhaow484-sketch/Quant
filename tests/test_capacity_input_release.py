"""容量研究按历史证据计上市观察龄，按固定的行情、估值和竞价回执复现。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import capacity_inputs as inputs
from quant_core import capacity_portfolio as portfolio
from quant_core.data_api import read_pinned_auction_capacity
from quant_core.lake import parquet_new
from quant_core.market_factor_store import write_object
from quant_core.market_month import file_reference
from quant_core.published_experiments import PublicationReader
from test_capacity_portfolio import _synthetic_panel


class CapacityInputsTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = SimpleNamespace(warehouse=self.root, data_root=self.root, reports=self.root / "reports")
        self.reader = PublicationReader(self.settings)

    def table(self, name, rows):
        path = self.root / (name + ".parquet")
        parquet_new(pd.DataFrame(rows), path)
        return file_reference(self.settings, path)

    def manifest(self, name, value):
        return write_object(self.settings, self.settings.reports / name, value)

    def test_market_age_uses_verified_identity_and_trading_calendar_before_the_research_window(self):
        days = pd.bdate_range("2025-01-02", periods=75).strftime("%Y-%m-%d").tolist()
        observations = [
            ("old", days[0], False, True, 10.0),
            ("old", days[66], False, True, 10.0),
            ("new", days[66], False, True, 10.0),
            ("unresolved", days[0], True, True, 10.0),
            ("unresolved", days[1], False, False, 10.0),
            ("unresolved", days[2], False, True, None),
            ("later", days[69], False, True, 20.0),
        ]
        source = pd.DataFrame(observations, columns=["security_id", "trade_date", "identity_warning", "units_verified", "close"])
        source["open"] = source["close"]
        source["stock_code"] = "600000.SH"  # Same code alone cannot transfer the old identity's age.
        market = {"months": {}}
        for month in sorted({d[:7] for d in days}):
            rows = source.loc[source.trade_date.str.startswith(month)]
            market["months"][month] = dict(calendar=[d for d in days if d.startswith(month)],
                                           data=self.table(month, rows))
        calendar, first = inputs.listing_evidence(self.reader, market, days[-1][:7])
        same_day = pd.DataFrame({"trade_date": days[66], "security_id": ["old", "new", "unresolved", "later"]})
        full = pd.concat([source.iloc[:1][["security_id", "trade_date"]], same_day], ignore_index=True)
        ages = inputs.listed_sessions(same_day, calendar, first)
        pd.testing.assert_series_equal(ages, inputs.listed_sessions(full, calendar, first).iloc[1:].reset_index(drop=True))
        self.assertEqual(ages.iloc[:2].tolist(), [67, 1])
        self.assertTrue(ages.iloc[2:].isna().all())

    def freeze_month(self):
        day = "2025-01-24"
        base = dict(security_id="stock-a", stock_code="600000.SH", trade_date=day, entry_candidate=True,
                    is_st=False, is_suspended=False, identity_warning=False, units_verified=True,
                    trade_status_native="0", open=10., high=11., low=9., close=10.,
                    amount_cny=35_000_000., open_post=10., close_post=10., post_chain="stable",
                    mom_20=.1, realized_vol_20=.2, amount_ratio_5_20=.3)
        market = {"months": {"2025-01": {"data": self.table("prices", [base]), "calendar": [day]}}}
        market_ref = self.manifest("market", market)
        label = self.table("labels", [dict(security_id="stock-a", trade_date=day,
                                          label_open_post_20=.05, label_open_post_valid_20=True)])
        lab = SimpleNamespace(marts={"2025-01": self.manifest("labels", {"partition": label})})
        auction = self.table("auction", [dict(security_id="stock-a", trade_date=day, status="traded",
                                              auction_amount_cny=1_000_000.)])
        auction_ref = self.manifest("auction", dict(kind="stock_opening_auction_v1", trade_date=day, expected=1, data=auction))
        source = self.manifest("finance_source", {"version": 1})
        conf = self.root / "config"
        conf.mkdir()
        (conf / "target_recovery_release_v1.json").write_text(json.dumps({"panel": source, "published": True}), encoding="utf8")
        finance = pd.DataFrame([["stock-a", day, 20., 1., .1, .2]], columns=inputs.FINANCE_COLUMNS)
        finance.attrs["dataset"] = "target_recovery_v1"
        with (patch.object(inputs, "PROJECT_ROOT", self.root), patch.object(inputs, "current_market", return_value=(market_ref, market)),
              patch.object(inputs, "source_pins", return_value={}), patch.object(inputs, "LabInputs", return_value=lab),
              patch.object(inputs, "releases", return_value={day: {"ref": auction_ref}}),
              patch.object(inputs, "latest_release", return_value=None), patch.object(inputs, "read_financial", return_value=finance)):
            bundle, ref = inputs.capture_inputs(self.settings, "2025-01", "2025-01", persist=True)
        self.assertEqual(inputs.pinned_inputs_ref(ref["sha256"]), ref)
        self.assertEqual(self.reader.json(ref), bundle)
        return bundle, ref, [market["months"]["2025-01"]["data"], label, bundle["finance"]["2025-01"]["data"], auction]

    def test_replay_is_independent_of_live_pointers_and_rejects_changed_source_bytes(self):
        bundle, _, assets = self.freeze_month()
        with patch.object(portfolio, "read_financial", side_effect=AssertionError("live finance lookup")):
            panel = portfolio.load_real_study_panel(self.settings, inputs=bundle)
            self.assertEqual(panel[["close", "ep", "auction_amount_cny", "listed_sessions"]].iloc[0].tolist(),
                             [10., .1, 1_000_000., 1])
            for asset in assets:
                path = self.root / asset["path"]
                known = path.read_bytes()
                with self.subTest(file=path.name):
                    try:
                        path.write_bytes(known + b"x")
                        with self.assertRaisesRegex(ValueError, "哈希"):
                            portfolio.load_real_study_panel(self.settings, inputs=bundle)
                    finally:
                        path.write_bytes(known)

    def test_pinned_auction_cannot_substitute_another_days_rows(self):
        expected = "2025-01-24"
        wrong = self.table("wrong", [dict(security_id="stock-a", status="traded", trade_date="2025-01-23",
                                         auction_amount_cny=500.)])
        ref = self.manifest("auction", {"kind": "stock_opening_auction_v1", "trade_date": expected,
                                        "expected": 1, "data": wrong})
        with self.assertRaises(ValueError):
            read_pinned_auction_capacity(self.settings, {expected: ref})

    def test_replay_incomplete_finance_pin_never_falls_back_to_live_values(self):
        bundle, _, _ = self.freeze_month()
        del bundle["finance"]["2025-01"]["data"]
        wrong = self.manifest(inputs.KIND + "/inputs", bundle)
        with patch.object(portfolio, "read_financial", side_effect=AssertionError("live finance lookup")):
            with self.assertRaises(ValueError):
                portfolio.run_capacity_study(self.settings, inputs_sha=wrong["sha256"])

    def test_small_capital_is_compared_to_equal_capital_and_matching_portfolio_rules(self):
        panel = _synthetic_panel(n_days=8, n_stocks=55)
        with (patch.object(portfolio, "capture_inputs", return_value=({}, None)),
              patch.object(portfolio, "load_real_study_panel", return_value=panel)):
            report = portfolio.run_capacity_study(self.settings, initial_cash=73_000)
        runs = {r["name"]: r for r in report["portfolios"]}
        configs = {c["name"]: c for c in report["configurations"]}
        pairs = {(c["initial_cash"], c["positions"]): c for c in report["comparisons"]}
        self.assertEqual(set(pairs), {(cash, n) for cash in (73_000, 1_000_000) for n in (30, 50)})
        for (cash, n), pair in pairs.items():
            with self.subTest(cash=cash, positions=n):
                suffix = "_small" if cash == 73_000 else ""
                strategy = f"size_neutral_combo_top{n}_auction_cap{suffix}"
                benchmark = f"identity_hash_top{n}_auction_cap{suffix}"
                self.assertEqual(configs[benchmark]["score_mask_col"], configs[strategy]["score_col"])
                for field in configs[strategy].keys() - {"name", "label", "score_col", "score_mask_col"}:
                    self.assertEqual(configs[strategy][field], configs[benchmark][field], field)
                self.assertEqual(runs[strategy]["initial_cash"], cash)
                self.assertEqual(runs[benchmark]["initial_cash"], cash)
                self.assertEqual(pair["strategy_net_return"], runs[strategy]["net_return"])
                self.assertEqual(pair["benchmark_net_return"], runs[benchmark]["net_return"])
                self.assertAlmostEqual(pair["excess_return"], runs[strategy]["net_return"] - runs[benchmark]["net_return"],
                                       places=6)
