"""Opt-in acceptance on the real frozen warehouse. This test never publishes artifacts."""
from datetime import date
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pandas as pd

from quant_core.config import load_settings
from legacy_ui import backtest as bt
from legacy_ui.data import Catalog, Reader, Ref, Research
from legacy_ui.research_views import monthly_quality, sample_volatility, stock_events, topn_repeats, topn_sample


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

    def test_current_quality_all_partitions_and_joint_count(self):
        from collections import Counter
        from quant_core.workbench.reports import QualityIndex
        index=QualityIndex(load_settings())
        self.assertFalse(index.issues)
        self.assertEqual(index.overview(),(6566854,5421462))
        self.assertEqual(len(index.months),70)
        self.assertEqual(len(index.items),13)
        totals=Counter()
        for month in index.months:
            for factor in index.items:
                day=index.days(month,factor.key)
                reasons=Counter()
                for row in day:
                    self.assertEqual(row['ok']+sum(row['why'].values()),row['total'])
                    reasons.update(row['why'])
                entry=index.cell(month,factor.key)
                self.assertEqual(dict(reasons),entry['why'])
                self.assertEqual(sum(row['ok'] for row in day),entry['ok'])
                totals[factor.key]+=entry['ok']
        self.assertEqual(index.parts['2021-01']['statistics']['total'],0)
        self.assertEqual(totals['size'],6565909)

    def test_actual_account_dates_phases_and_benchmarks(self):
        from quant_core.workbench.reports import Archive, BENCHMARKS, account, benchmark, parquet
        a=Archive(load_settings(),'price_volume_v1')
        for phase in (0,1,20):
            rows,stats,phases,issues=account(a,'M0',phase)
            self.assertEqual(issues,{})
            self.assertEqual(len(phases),21)
            held=next(r for r in rows if r['holdings'])
            for r in [held,next(r for r in rows if not r['holdings'])] if phase==0 else [held]:
                params=['M0',phase,r['date']]
                where="WHERE strategy=? AND phase=? AND scenario='base' AND date=?"
                nav=parquet(a.output('nav','M0'),where=where,params=params).iloc[0]
                book=parquet(a.output('holdings','M0'),where=where,params=params,order='ORDER BY security_id,entry_date')
                self.assertAlmostEqual(r['equity'],nav.equity)
                self.assertAlmostEqual(r['cash'],nav.cash)
                self.assertEqual([h['code'] for h in r['holdings']],book.stock_code.tolist())
                for h,(_,orig) in zip(r['holdings'],book.iterrows()):
                    self.assertAlmostEqual(h['value'],orig.value)
                    self.assertAlmostEqual(h['weight'],orig.value/nav.equity)
                self.assertAlmostEqual(nav.cash+book.value.sum(),nav.equity)
            if phase==0:
                dates=[r['date'] for r in rows]
                indices=[benchmark(a.reader,dates,c) for c in BENCHMARKS.values() if c]
                self.assertEqual(len({round(curve[-1],7) for curve in indices}),3)
                self.assertTrue(all(len(curve)==len(rows) for curve in indices))
