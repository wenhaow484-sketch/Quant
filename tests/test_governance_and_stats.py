"""覆盖新增基础与研究防错模块（http_guard / schemas / data_api / universe_rules / research_stats / rank_exit）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from quant_core import data_api, lhb_catalog, opening_auction, schemas
from quant_core.backtest_contract import SCENARIOS
from quant_core.http_guard import HttpGuardError, new_guarded_session, read_bounded_body, validate_https_url
from quant_core.lake import parquet_new
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.market_month import file_reference
from quant_core.rank_exit import RankAccount, account_stats
from quant_core.research_stats import (
    FormulaEconomicsError,
    TrialLedger,
    benjamini_hochberg_fdr,
    causal_capacity_limit,
    classify_capacity_realism,
    neutralize_cross_section,
    newey_west_tstat,
    realistic_trade_cost,
    validate_economic_formula,
)
from quant_core.universe_rules import UniverseFilterConfig, closing_freshness_status, eligible_universe


class HttpGuardTests(unittest.TestCase):
    def test_validate_https_url_blocks_unsafe_targets(self):
        self.assertEqual(
            validate_https_url("https://teajoin.com/api", allowed_hosts=("teajoin.com",)),
            "https://teajoin.com/api",
        )
        for bad in (
            "http://teajoin.com/api",
            "https://evil.invalid/api",
            "https://teajoin.com:8443/api",
            "https://user:pass@teajoin.com/api",
            "",
        ):
            with self.assertRaises(HttpGuardError):
                validate_https_url(bad, allowed_hosts=("teajoin.com",))

    def test_session_disables_trust_env_and_bounded_body_guards_size_and_secrets(self):
        session = new_guarded_session()
        try:
            self.assertFalse(session.trust_env)
        finally:
            session.close()

        class FakeResponse:
            def __init__(self, chunks):
                self._chunks = chunks

            def iter_content(self, _chunk_size):
                return iter(self._chunks)

        self.assertEqual(read_bounded_body(FakeResponse([b"hello", b" world"]), max_bytes=32), b"hello world")
        with self.assertRaises(HttpGuardError):
            read_bounded_body(FakeResponse([b"x" * 20, b"y" * 20]), max_bytes=30)
        with self.assertRaises(HttpGuardError):
            read_bounded_body(FakeResponse([b'{"err":"secret-token-999"}']), max_bytes=128, secrets=("secret-token-999",))


class DataApiAndSchemaTests(unittest.TestCase):
    def test_schema_validation_and_markdown_summary(self):
        missing = schemas.validate_columns("opening_auction_base", ["trade_date", "stock_code"])
        self.assertIn("auction_volume_shares", missing)
        summary = schemas.render_markdown_summary()
        self.assertIn("opening_auction_daily", summary)
        self.assertIn("lhb_events", summary)

    def test_data_api_reads_closing_auction_and_inventory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(
                warehouse=root,
                raw=root / "raw",
                core=root / "core",
                mart=root / "mart",
                state=root / "state",
                reports=root / "reports",
            )
            for p in (settings.raw, settings.core, settings.mart, settings.state, settings.reports):
                p.mkdir(parents=True, exist_ok=True)

            # 1) 构造盘后收盘日分区
            day = "2026-11-30"
            closing_df = pd.DataFrame(
                [
                    dict(trade_date=day, security_id="id1", stock_code="000001.SZ", open=10.0, close=10.5),
                    dict(trade_date=day, security_id="id2", stock_code="600000.SH", open=8.0, close=8.2),
                ]
            )
            c_path = settings.mart / "closing_update_v1" / day / "bars.parquet"
            parquet_new(closing_df, c_path)
            c_ref = file_reference(settings, c_path)
            rel_ref = write_object(
                settings,
                settings.reports / "closing_update_v1" / "releases",
                dict(kind="closing_update_v1", as_of=day, dates=[day], days={day: dict(data=c_ref)}),
            )
            update_pointer(settings.reports / "closing_update_v1" / "current.json", rel_ref)

            loaded_day = data_api.read_closing_day(settings)
            self.assertEqual(loaded_day["stock_code"].tolist(), ["000001.SZ", "600000.SH"])
            filtered = data_api.read_closing_range(settings, day_from=day, day_to=day, symbols=["600000.sh"])
            self.assertEqual(filtered["stock_code"].tolist(), ["600000.SH"])
            pinned = data_api.read_pinned_parquet(c_path, columns=("stock_code", "close"))
            self.assertEqual(list(pinned.columns), ["stock_code", "close"])

            # 2) 构造开盘竞价分区，验证 verified_only 默认过滤掉未核准行
            auction_df = pd.DataFrame(
                [
                    dict(
                        trade_date=day,
                        security_id="id1",
                        stock_code="000001.SZ",
                        auction_price="10.0000",
                        auction_volume_shares=1000,
                        auction_amount_cny="10000.00",
                        price_basis="daily_open_checked_with_ifind",
                        status="traded",
                        source="iFinD",
                        received_at="2026-11-30T12:30:00Z",
                        provider_available_at=None,
                        raw_sha256="a" * 64,
                        version="v1",
                    ),
                    dict(
                        trade_date=day,
                        security_id="id2",
                        stock_code="600000.SH",
                        auction_price=None,
                        auction_volume_shares=None,
                        auction_amount_cny=None,
                        price_basis=None,
                        status="missing_value",
                        source="iFinD",
                        received_at="2026-11-30T12:30:00Z",
                        provider_available_at=None,
                        raw_sha256="b" * 64,
                        version="v1",
                    ),
                ],
                dtype=object,
            )
            auction_df["auction_volume_shares"] = pd.array(auction_df["auction_volume_shares"], dtype="Int64")
            ref, report = opening_auction.stage_partition(
                settings, day, {"sha256": "s"}, [], "v1", auction_df, opening_auction.SCHEMA, {"000001.SZ", "600000.SH"}
            )
            opening_auction.register_partitions(settings, [(ref, report, None)])
            verified = data_api.read_auction(settings, day_from=day, day_to=day, verified_only=True)
            all_rows = data_api.read_auction(settings, day_from=day, day_to=day, verified_only=False)
            self.assertEqual(verified["stock_code"].tolist(), ["000001.SZ"])
            self.assertEqual(all_rows["stock_code"].tolist(), ["000001.SZ", "600000.SH"])
            self.assertEqual(all_rows.attrs["total_rows"], 2)
            self.assertEqual(all_rows.attrs["returned_rows"], 2)
            self.assertFalse(all_rows.attrs["truncated"])

            # 显式传入小 limit 时必须标注截断元数据并发出 UserWarning
            import warnings

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                capped = data_api.read_auction(settings, day_from=day, day_to=day, verified_only=False, limit=1)
            self.assertEqual(len(capped), 1)
            self.assertEqual(capped.attrs["total_rows"], 2)
            self.assertEqual(capped.attrs["returned_rows"], 1)
            self.assertTrue(capped.attrs["truncated"])
            self.assertTrue(any(issubclass(w.category, UserWarning) for w in caught))

            # 3) 空龙虎榜安全返回空 DataFrame 字典，inventory 返回完整状态
            lhb_empty = data_api.read_lhb(settings, day=day)
            self.assertTrue(lhb_empty["events"].empty)
            self.assertFalse(lhb_catalog.db_path(settings).exists())
            inv = data_api.dataset_inventory(settings)
            self.assertTrue(inv["closing_daily"]["available"])
            self.assertEqual(inv["opening_auction"]["latest_day"], day)


class UniverseAndResearchStatsTests(unittest.TestCase):
    def test_eligible_universe_filters_st_new_listings_and_illiquid(self):
        frame = pd.DataFrame(
            [
                dict(
                    trade_date="2026-11-30",
                    stock_code="000001.SZ",
                    entry_candidate=True,
                    is_st=False,
                    is_suspended=False,
                    identity_warning=False,
                    units_verified=True,
                    trade_status_native="0",
                    listed_sessions=120,
                    avg_amount_20d_cny=50_000_000.0,
                ),
                dict(
                    trade_date="2026-11-30",
                    stock_code="000002.SZ",
                    entry_candidate=True,
                    is_st=True,  # 即便 entry_candidate=True，也必须被 ST 门禁拦截
                    is_suspended=False,
                    identity_warning=False,
                    units_verified=True,
                    trade_status_native="0",
                    listed_sessions=120,
                    avg_amount_20d_cny=80_000_000.0,
                ),
                dict(
                    trade_date="2026-11-30",
                    stock_code="301999.SZ",
                    entry_candidate=True,
                    is_st=False,
                    is_suspended=False,
                    identity_warning=False,
                    units_verified=True,
                    trade_status_native="0",
                    listed_sessions=10,  # 次新股
                    avg_amount_20d_cny=90_000_000.0,
                ),
                dict(
                    trade_date="2026-11-30",
                    stock_code="600003.SH",
                    entry_candidate=True,
                    is_st=False,
                    is_suspended=False,
                    identity_warning=False,
                    units_verified=True,
                    trade_status_native="0",
                    listed_sessions=200,
                    avg_amount_20d_cny=5_000_000.0,  # 低于 3000 万流动性底线
                ),
                dict(
                    trade_date="2026-11-30",
                    stock_code="920001.BJ",  # 北交所不在范围
                    entry_candidate=True,
                    is_st=False,
                    is_suspended=False,
                    identity_warning=False,
                    units_verified=True,
                    trade_status_native="0",
                    listed_sessions=200,
                    avg_amount_20d_cny=80_000_000.0,
                ),
            ]
        )
        mask = eligible_universe(frame, UniverseFilterConfig(min_listed_sessions=60, min_avg_amount_20d_cny=30_000_000.0))
        self.assertEqual(frame.loc[mask, "stock_code"].tolist(), ["000001.SZ"])

        # 缺关键列时禁止静默放行，必须抛出 ValueError
        minimal = pd.DataFrame({"stock_code": ["600519.SH"]})
        with self.assertRaisesRegex(ValueError, "is_st"):
            eligible_universe(minimal)

    def test_closing_freshness_detects_silent_stale_schedule(self):
        tz = timezone(timedelta(hours=8))
        wed_night = datetime(2026, 12, 2, 21, 0, tzinfo=tz)
        sessions = ["2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"]
        def check(day, **kwargs):
            return closing_freshness_status(day, day, now=wed_night, calendar_days=sessions, **kwargs)
        self.assertEqual(check("2026-12-02")["editable_day"], "2026-12-02")
        self.assertEqual(check("2026-12-01")["level"], "warning")
        self.assertIsNone(check("2026-12-01")["editable_day"])
        stale = check("2026-11-26")
        self.assertEqual(stale["level"], "stale")
        self.assertEqual(stale["weekday_lag"], 4)
        self.assertIsNone(stale["editable_day"])
        self.assertIsNone(check("2026-12-03")["editable_day"])
        for evidence in (None, ["2026-11-23", "2026-11-24"]):
            unknown = closing_freshness_status("2026-11-24", "2026-11-24", now=wed_night, calendar_days=evidence)
            self.assertEqual(unknown["state"], "calendar_unknown")
            self.assertIsNone(unknown["editable_day"])

        # 国庆假期（2026-10-05）传入正式交易日历不应误报滞后
        cal = ["2026-09-29", "2026-09-30", "2026-10-09", "2026-10-12"]
        holiday = closing_freshness_status(
            "2026-09-30",
            "2026-09-30",
            now=datetime(2026, 10, 5, 16, 0, tzinfo=tz),
            calendar_days=cal,
        )
        self.assertEqual(holiday["level"], "ok")
        self.assertEqual(holiday["state"], "holiday")
        self.assertEqual(holiday["weekday_lag"], 0)
        self.assertEqual(holiday["editable_day"], "2026-09-30")

        # 交易日 17:00（早于 20:30 发布点）仅更新至上一交易日应显示 pending_release 而非滞后
        pre_publish = closing_freshness_status(
            "2026-09-30",
            "2026-09-30",
            now=datetime(2026, 10, 9, 17, 0, tzinfo=tz),
            calendar_days=cal,
        )
        self.assertEqual(pre_publish["level"], "ok")
        self.assertEqual(pre_publish["state"], "pending_release")
        self.assertIsNone(pre_publish["editable_day"])

    def test_validate_economic_formula_blocks_mixed_post_and_unadjusted_shares(self):
        from quant_core.formula_service import (
            validated_compile_formula,
            validated_preview_formula,
            validated_publish_formula,
        )

        # 合法公式通过
        validate_economic_formula("close_post/lag(close_post,1)-1")
        validated_compile_formula("close_post/lag(close_post,1)-1")
        validate_economic_formula("-rolling_mean((high-low)/open,20)")
        validate_economic_formula("-log(rolling_mean(amount_cny,20))")
        # 混算复权价与未复权股数被拒绝
        with self.assertRaises(FormulaEconomicsError):
            validate_economic_formula("-log(close_post*rolling_mean(volume_shares,20)/rolling_mean(close_post*volume_shares,20))")
        # 未复权名义股价直接做因子或进跨日窗口被拒绝（含预览与发布统一入口）
        with self.assertRaises(FormulaEconomicsError):
            validate_economic_formula("-log(close)")
        with self.assertRaises(FormulaEconomicsError):
            validate_economic_formula("close/lag(close,1)-1")
        with self.assertRaises(FormulaEconomicsError):
            validated_preview_formula(SimpleNamespace(), {}, "close/lag(close,1)-1", "2026-10")
        with self.assertRaises(FormulaEconomicsError):
            validated_publish_formula(SimpleNamespace(), {}, "bad", "close/lag(close,1)-1")

    def test_neutralize_cross_section_preserves_nan_and_orthogonalizes(self):
        rng = np.random.default_rng(7)
        size = rng.normal(20.0, 1.5, 60)
        alpha = rng.normal(0.0, 0.5, 60)
        factor = pd.Series(2.5 * size + alpha)
        exp_df = pd.DataFrame({"log_mcap": size})
        exp_df.iloc[0, 0] = np.nan
        resid = neutralize_cross_section(factor, exp_df)
        self.assertTrue(pd.isna(resid.iloc[0]))
        corr = np.corrcoef(resid.iloc[1:], size[1:])[0, 1]
        self.assertAlmostEqual(corr, 0.0, places=10)

    def test_newey_west_inflates_se_under_autocorrelation_and_fdr(self):
        rng = np.random.default_rng(123)
        eps = rng.normal(0.0, 0.02, 400)
        ar = np.zeros(400)
        for i in range(1, 400):
            ar[i] = 0.85 * ar[i - 1] + eps[i]
        ar += 0.03
        naive = newey_west_tstat(ar, lag=0)
        hac = newey_west_tstat(ar, lag=20)
        self.assertGreater(hac.se, naive.se * 2.0)
        self.assertLess(abs(hac.t_stat), abs(naive.t_stat))

        qvals = benjamini_hochberg_fdr({"h1": 0.001, "h2": 0.02, "h3": 0.4, "h4": 0.8})
        self.assertAlmostEqual(qvals["h1"], 0.004)
        self.assertAlmostEqual(qvals["h2"], 0.04)
        self.assertLessEqual(qvals["h1"], qvals["h2"])

    def test_capacity_cost_and_trial_ledger(self):
        self.assertEqual(causal_capacity_limit(10_000_000, 400_000), 60_000.0)
        self.assertEqual(
            classify_capacity_realism(total_fills=2541, fills_over_1pct_day=2500, fills_over_100pct_day=254),
            "UNTRADABLE_QUOTE_ONLY",
        )
        self.assertEqual(
            classify_capacity_realism(total_fills=100, fills_over_1pct_day=2, fills_over_100pct_day=0),
            "TRADABLE",
        )
        before = realistic_trade_cost(100_000.0, is_sell=True, trade_date="2023-08-25")
        after = realistic_trade_cost(100_000.0, is_sell=True, trade_date="2023-08-28")
        self.assertAlmostEqual(before["stamp_tax"], 100.0)
        self.assertAlmostEqual(after["stamp_tax"], 50.0)
        self.assertAlmostEqual(after["transfer_fee"], 1.0)

        with TemporaryDirectory() as tmp:
            ledger = TrialLedger(Path(tmp) / "trials.jsonl")
            ledger.record(hypothesis_id="f1", window="2013-2020", horizon=20, nw_tstat=3.5, p_value=0.0005, admitted=True)
            ledger.record(hypothesis_id="f2", window="2013-2020", horizon=20, nw_tstat=1.2, p_value=0.23, admitted=False)
            self.assertEqual(len(ledger.load_all(window="2013-2020")), 2)
            fdr = ledger.cumulative_fdr(window="2013-2020")
            self.assertAlmostEqual(fdr["0:f1:h20"], 0.001)

    def test_rank_account_reports_stress_equity_for_stale_holdings(self):
        days = pd.bdate_range("2024-01-02", periods=3)
        bar_ok = SimpleNamespace(
            stock_code="A",
            rank=1,
            open=10.0,
            close=10.0,
            open_post=10.0,
            close_post=10.0,
            limit_up=11.0,
            limit_down=9.0,
            is_suspended=False,
            is_st=False,
            identity_warning=False,
            trade_status_native="0",
            open_post_verified=True,
            post_chain="same",
            volume_shares=1_000_000.0,
        )
        bar_halt = SimpleNamespace(**(vars(bar_ok) | {"is_suspended": True}))
        book = RankAccount(keep=4, size=1, capital=100_000.0)
        book.step(days[1], days[0], {"A": bar_ok}, ["A"], {"A": bar_ok}, {}, SCENARIOS["base"])
        book.step(days[2], days[1], {"A": bar_halt}, ["A"], {"A": bar_halt}, {}, SCENARIOS["base"])
        nav = pd.DataFrame(book.nav)
        orders = pd.DataFrame(book.orders)
        self.assertIn("stress_equity", nav.columns)
        self.assertLess(nav["stress_equity"].iloc[-1], nav["equity"].iloc[-1])
        stats = account_stats(nav, orders, book.initial)
        self.assertGreater(stats["stale_share_at_end"], 0.9)
        self.assertAlmostEqual(stats["end_stress_equity"], nav["stress_equity"].iloc[-1])


if __name__ == "__main__":
    unittest.main()
