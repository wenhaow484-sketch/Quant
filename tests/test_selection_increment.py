"""Account prefixes, fixed controls, factor-only populations and dated sector checks."""
from dataclasses import replace
import unittest

import numpy as np
import pandas as pd

from quant_core.backtest_contract import comparison_contracts
from quant_core.lab_benchmark import exposure_attribution
from quant_core.lab_data import scoring_mask
from quant_core.lab_diagnostics import quote_paths
from quant_core.lab_training import control_scores
from quant_core.selection_exposure import exposure_rows,sector_snapshot
from quant_core.top4_portfolio import simulate
from test_backtest_contract import bar


class SelectionIncrementTests(unittest.TestCase):
    def test_continuous_ledger_has_exact_prefix_including_blocked_exit(self):
        days=pd.bdate_range('2025-01-02',periods=10)
        prior=pd.Timestamp('2024-12-31')
        contract=replace(comparison_contracts()['B'],hold_market_days=2,rebalance_interval=3,
                         incomplete_cycle_policy='continuous')
        signals={k:[(1,'stable','000001.SZ',10.)] for k in [prior,*days]}
        bars={d:{'stable':bar(is_suspended=i in (2,3))} for i,d in enumerate(days)}
        def run(cut):
            return simulate(days[:cut],prior,bars,signals,'xgb',0,'base',{},contract=contract,schedule_calendar=days)
        for short,long in zip(run(4),run(10)):
            pd.testing.assert_frame_equal(short,long.loc[long.date.le(days[3])].reset_index(drop=True),check_exact=True)
        self.assertTrue(run(4)[2].iloc[-1].overdue)
        self.assertGreater(run(4)[0].iloc[-1].positions,0)
        unknown=simulate(list(days[:1]),prior,bars,signals,'xgb',0,'base',{},contract=contract)[2]
        self.assertTrue(pd.isna(unknown.due_date.iloc[0]))

    def test_cash_and_overnight_attribution_reconcile_with_costs(self):
        days=pd.date_range('2025-01-02',periods=2)
        bench=pd.DataFrame(dict(trade_date=days,open=[100.,120.],close=[110.,100.]))
        nav=pd.DataFrame(dict(date=days,cash=100.,equity=100.,costs=0.))
        opening=pd.DataFrame(dict(date=days,open_stock_weight=0.,carried_open_value=0.))
        a=exposure_attribution(nav,bench,opening,100.)
        np.testing.assert_allclose(a.holding_contribution,0)
        np.testing.assert_allclose(a.cash_contribution,[ -.1,0.],atol=1e-12)
        nav=nav.assign(cash=[0.,118.],equity=[110.,118.],costs=[0.,2.])
        b=exposure_attribution(nav,bench,opening.assign(open_stock_weight=[1.,0.]),100.)
        np.testing.assert_allclose(b.matched_nav,[1.1,1.2])
        np.testing.assert_allclose(b.holding_contribution,0,atol=1e-12)
        self.assertAlmostEqual(b.cost_contribution.iloc[-1],-.02)

    def test_hash_keeps_day_and_identity_order_after_shuffle_or_future_changes(self):
        f=pd.DataFrame(dict(security_id=list('abcdef'),trade_date=pd.Timestamp('2025-01-02'),target=range(6)))
        before=control_scores(f)
        after=control_scores(f.sample(frac=1,random_state=4).assign(target=np.nan))
        pd.testing.assert_series_equal(before.sort_index(),after.sort_index())
        self.assertEqual(before.nunique(),6)
        self.assertFalse(before.equals(control_scores(f.assign(trade_date=pd.Timestamp('2025-01-03')))))

    def test_factor_only_pool_is_dated_and_ignores_label(self):
        f=pd.DataFrame(dict(entry_candidate=[True,True,True,False],features_valid=[False,True,True,True],
            feature_available_at=[1,1,3,1],earliest_decision_at=[2]*4,bp=[1.,np.nan,2.,3.],target=np.nan))
        p=dict(factors=['bp'],candidate_policy='selected_factors')
        self.assertEqual(scoring_mask(f,p).tolist(),[True,False,False,False])
        self.assertEqual(scoring_mask(f,{}).tolist(),[False,True,False,False])
        self.assertTrue(scoring_mask(f,p).equals(scoring_mask(f.assign(target=100),p)))

    def test_twenty_day_return_first_realizes_twenty_days_after_entry(self):
        days=pd.bdate_range('2025-01-02',periods=24)
        groups=pd.DataFrame(dict(trade_date=days[:3],stage='diagnostic',horizon=20,factor_id='bp',
                                 quantile=1,complete_labels=True,quote_return=.1))
        rows=quote_paths(groups,days).sort_values('signal_date')
        self.assertEqual(rows.entry_date.tolist(),days[1:4].tolist())
        self.assertEqual(rows.realization_date.tolist(),days[21:24].tolist())
        clipped=quote_paths(groups,days[:20])
        self.assertTrue(clipped.quote_nav.isna().all())

    def test_sector_interval_boundary_conflict_and_unknown_value_denominator(self):
        intervals=pd.DataFrame([('a','20210101','20210730','1','旧'),('a','20210730',None,'2','新'),
                                ('b','20210730',None,'2','新')],columns=['stock_symbol','in_date','out_date','l1_code','l1_name'])
        point=pd.DataFrame([('a','2','新'),('b','1','旧')],columns=['stock_symbol','industry_code','industry_name'])
        catalog=point[['industry_code','industry_name']]
        sec=sector_snapshot(['a','b'],'2021-07-30',intervals,point,catalog)
        self.assertEqual(sec.iloc[0].sector,'新')
        self.assertTrue(pd.isna(sec.iloc[1].sector))
        nav=pd.DataFrame([dict(phase=0,cash=50.,equity=150.)])
        hold=pd.DataFrame(dict(phase=0,security_id=['aa','bb'],stock_code=['a','b'],value=[40.,60.]))
        caps=hold.iloc[:1][['security_id','stock_code']].assign(a_share_cap_cny=1000.)
        r=exposure_rows(nav,hold,sec,caps)[0]
        self.assertAlmostEqual(r['industry_unknown'],.6)
        self.assertAlmostEqual(r['cap_unknown'],.6)
        self.assertAlmostEqual(r['stock_hhi'],.52)
