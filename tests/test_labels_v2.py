"""V2标签仅离线：市场时钟、暂停复牌、成交未知、现金回收与时点泄漏。"""
import unittest

import numpy as np
import pandas as pd

from quant_core.labels_v2 import build_labels_v2,label_training_mask,feature_matrix_v2


class LabelsV2Tests(unittest.TestCase):
    def setUp(self):
        self.days=pd.bdate_range('2023-01-02',periods=90);self.i=10;self.code='000001.SZ';n=len(self.days)
        keys=pd.DataFrame({'stock_code':self.code,'trade_date':self.days})
        price=np.arange(n,dtype=float)+100
        self.tables={'daily_prices':keys.assign(open=price,close=price+1,volume_shares=1000.,trade_status_native=0,
                limit_up=price*1.1,limit_down=price*.9),
            'status_daily':keys.assign(is_suspended=False,is_st=False),
            'universe':keys.assign(identity_warning=False)}
        self.base=keys.iloc[[self.i]].reset_index(drop=True).assign(mom_5=.05,mom_10=.1,mom_20=.2,label_20=.3,
            is_st=False,is_suspended=False,entry_candidate=True,features_valid=True,research_ready=False)
        self.base['feature_available_at']=(self.base.trade_date+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')

    def build(self,**kwargs):return build_labels_v2(self.base,self.tables,self.days,source_versions=[{'synthetic':True}],**kwargs)
    def suspend(self,*offsets):
        for offset in offsets:
            i=self.i+offset
            self.tables['status_daily'].loc[i,'is_suspended']=True
            self.tables['daily_prices'].loc[i,['trade_status_native','volume_shares']]=[1,0]

    def test_holds_twenty_full_market_days_and_exits_at_plus_twenty_one(self):
        frame,report=self.build();row=frame.iloc[0]
        self.assertEqual(row.entry_trade_date_v2,self.days[self.i+1]);self.assertEqual(row.holding_end_date_v2,self.days[self.i+20])
        self.assertEqual(row.planned_exit_date_v2,self.days[self.i+21])
        self.assertAlmostEqual(row.planned_open_return_candidate_v2,131/111-1)
        self.assertEqual(row.label_20,.3);self.assertTrue(report['features_unchanged'])
        self.assertFalse(row.opening_auction_fill_verified_v2);self.assertTrue(pd.isna(row.actual_exit_return_v2))

    def test_suspension_inside_holding_does_not_erase_a_later_valid_planned_exit(self):
        self.suspend(8,9,10);frame,_=self.build();row=frame.iloc[0]
        self.assertTrue(row.event_suspended_any_20_v2);self.assertTrue(row.event_resumed_20_v2)
        self.assertTrue(pd.notna(row.planned_open_return_candidate_v2));self.assertTrue(row.entry_candidate)
        self.assertEqual(row.planned_exit_date_v2,self.days[self.i+21])

    def test_suspension_at_entry_is_an_outcome_not_a_historical_pool_filter(self):
        self.suspend(1);frame,_=self.build();row=frame.iloc[0]
        self.assertEqual(len(frame),1);self.assertTrue(row.entry_candidate)
        self.assertFalse(row.entry_attempt_price_eligible_v2);self.assertTrue(pd.isna(row.planned_open_return_candidate_v2))

    def test_blocked_exit_delays_by_market_days_without_changing_planned_horizon(self):
        self.suspend(21,22,23);frame,_=self.build();row=frame.iloc[0]
        self.assertTrue(row.event_plan_exit_obstacle_v2);self.assertEqual(row.candidate_exit_delay_market_days_v2,3)
        self.assertEqual(row.candidate_exit_date_v2,self.days[self.i+24]);self.assertTrue(pd.isna(row.planned_open_return_candidate_v2))
        self.assertTrue(pd.notna(row.delayed_open_return_candidate_v2));self.assertTrue(pd.isna(row.actual_exit_return_v2))

    def test_unknown_between_planned_and_possible_exit_cannot_be_silently_skipped(self):
        self.suspend(21)
        self.tables['status_daily']=self.tables['status_daily'].drop(self.i+22)
        frame,_=self.build();row=frame.iloc[0]
        self.assertTrue(pd.isna(row.delayed_open_return_candidate_v2));self.assertEqual(row.exit_resolution_v2,'unknown_before_candidate_exit')

    def test_unresolved_exit_is_censored_and_never_assigned_minus_one(self):
        self.suspend(*range(21,43));frame,_=self.build(max_exit_delay=20);row=frame.iloc[0]
        self.assertEqual(row.exit_resolution_v2,'exit_unobserved_or_censored')
        self.assertTrue(pd.isna(row.actual_exit_return_v2));self.assertTrue(pd.isna(row.terminal_valuation_return_v2))

    def test_delisting_uses_official_evidence_without_dropping_or_zeroing_sample(self):
        frame,_=self.build(delisted={self.code:str(self.days[self.i+19].date())});row=frame.iloc[0]
        self.assertTrue(row.event_delisted_before_exit_v2);self.assertTrue(row.entry_candidate)
        self.assertTrue(pd.isna(row.actual_exit_return_v2));self.assertEqual(row.planned_exit_state_v2,'known_delisted')
        self.assertEqual(row.mom_20,.2)

    def test_missing_lifecycle_population_does_not_create_false_delisting_negatives(self):
        frame,_=self.build();self.assertTrue(pd.isna(frame.iloc[0].event_delisted_before_exit_v2))

    def test_future_st_is_an_event_not_a_current_feature(self):
        self.tables['status_daily'].loc[self.i+5:,'is_st']=True
        frame,_=self.build();row=frame.iloc[0]
        self.assertTrue(row.event_st_any_20_v2);self.assertTrue(row.event_new_st_20_v2)
        self.assertFalse(row.is_st);self.assertTrue(row.entry_candidate)

    def test_missing_state_keeps_unknown_and_observed_event_is_still_positive(self):
        self.tables['status_daily']=self.tables['status_daily'].drop(self.i+5)
        frame,_=self.build();self.assertTrue(pd.isna(frame.iloc[0].event_suspended_any_20_v2))
        self.suspend(8);frame,_=self.build();self.assertTrue(frame.iloc[0].event_suspended_any_20_v2)

    def test_limit_touch_is_a_conservative_obstacle_not_actual_failed_fill_evidence(self):
        p=self.i+1;self.tables['daily_prices'].loc[p,'limit_up']=self.tables['daily_prices'].loc[p,'open']
        frame,_=self.build();row=frame.iloc[0]
        self.assertEqual(row.entry_attempt_state_v2,'adverse_limit_execution_unknown')
        self.assertTrue(pd.notna(row.open_to_open_quote_return_v2));self.assertTrue(pd.isna(row.planned_open_return_candidate_v2))
        self.assertFalse(row.actual_fills_verified_v2)

    def test_zero_limit_cannot_be_assumed_to_be_verified_unlimited_ipo(self):
        self.tables['daily_prices'].loc[self.i+1,'limit_up']=0
        frame,_=self.build();self.assertEqual(frame.iloc[0].entry_attempt_state_v2,'missing_or_unknown_open_evidence')

    def test_market_calendar_hole_is_rejected_instead_of_compressing_stock_bars(self):
        with self.assertRaises(ValueError):build_labels_v2(self.base,self.tables,self.days.delete(self.i+3),source_versions=[])

    def settlement(self,**changes):
        value={'stock_code':self.code,'trade_date':self.days[self.i],'entry_date':self.days[self.i+1],'exit_date':self.days[self.i+21],
            'entry_cash_total':1000.,'exit_cash_net':1090.,'dividend_cash':20.,'terminal_value':0.,'kind':'REALIZED_EXIT',
            'known_at':str(self.days[self.i+22].date())+'T12:00:00+08:00','evidence_id':'synthetic-reviewed-ledger',
            'evidence_uri':'synthetic://broker-cashflows','cashflows_complete':True,'fills_verified':True}
        return pd.DataFrame([value|changes])

    def test_verified_cash_return_includes_net_proceeds_dividends_and_all_entry_cost(self):
        frame,_=self.build(settlements=self.settlement());row=frame.iloc[0]
        self.assertAlmostEqual(row.actual_exit_return_v2,.11);self.assertTrue(row.actual_fills_verified_v2)
        self.assertFalse(row.opening_auction_fill_verified_v2);self.assertTrue(pd.isna(row.terminal_valuation_return_v2))

    def test_verified_terminal_valuation_is_separate_from_realized_exit(self):
        frame,_=self.build(settlements=self.settlement(kind='VERIFIED_TERMINAL_VALUATION',exit_cash_net=0.,terminal_value=500.))
        self.assertAlmostEqual(frame.iloc[0].terminal_valuation_return_v2,-.48);self.assertTrue(pd.isna(frame.iloc[0].actual_exit_return_v2))

    def test_corporate_action_nominal_price_loss_is_not_actual_economic_loss(self):
        plain=self.tables['daily_prices']
        for offset,value in ((1,100.),(21,50.)):
            i=self.i+offset;plain.loc[i,['open','limit_up','limit_down']]=[value,value*1.1,value*.9]
        frame,_=self.build(settlements=self.settlement(exit_cash_net=1000.,dividend_cash=0.))
        self.assertAlmostEqual(frame.iloc[0].open_to_open_quote_return_v2,-.5)
        self.assertAlmostEqual(frame.iloc[0].actual_exit_return_v2,0.)
        self.assertEqual(list(feature_matrix_v2(frame)),['mom_5','mom_10','mom_20','is_st','is_suspended'])

    def test_unverified_or_premature_settlement_cannot_supply_final_return(self):
        for change in ({'fills_verified':False},{'cashflows_complete':False},{'known_at':'2023-01-01T00:00:00+08:00'},{'entry_cash_total':0.}):
            with self.assertRaises(ValueError):self.build(settlements=self.settlement(**change))

    def test_training_requires_horizon_maturity_and_explicit_price_assumption(self):
        frame,_=self.build();cutoff=self.days[self.i+22]
        with self.assertRaises(ValueError):label_training_mask(frame,cutoff,target='planned_open_return_candidate_v2')
        self.assertFalse(label_training_mask(frame,self.days[self.i+20],target='event_suspended_any_20_v2').iloc[0])
        self.assertTrue(label_training_mask(frame,cutoff,target='planned_open_return_candidate_v2',allow_price_assumptions=True).iloc[0])
        self.assertFalse(label_training_mask(frame,cutoff,target='actual_exit_return_v2').iloc[0])

    def test_daily_quote_labels_are_not_available_at_the_opening_auction(self):
        frame,_=self.build();row=frame.iloc[0]
        boundary=pd.Timestamp(row.planned_exit_date_v2)+pd.Timedelta(hours=10)
        self.assertFalse(label_training_mask(frame,boundary,target='planned_open_return_candidate_v2',allow_price_assumptions=True).iloc[0])
        self.assertLess(row.signal_calculated_at_v2,row.entry_auction_deadline_v2)
        self.assertFalse(row.opening_price_timestamp_verified_v2)

    def test_future_perturbation_preserves_every_base_column_and_ipo_feature_invalidity(self):
        self.base['features_valid']=False;before=self.base.copy(deep=True)
        self.tables['daily_prices'].loc[self.i+2:,'open']*=1.5
        self.suspend(7,8);frame,_=self.build(delisted={self.code:str(self.days[self.i+15].date())})
        pd.testing.assert_frame_equal(frame[before.columns],before)

    def test_source_conflicting_status_blocks_v2_publication(self):
        self.tables['status_daily'].loc[self.i+2,'is_suspended']=True
        _,report=self.build();self.assertFalse(report['structural_pass']);self.assertEqual(report['source_state_conflicts'],1)

    def test_right_boundary_is_null_and_not_a_false_no_event(self):
        self.tables={n:f.loc[f.trade_date<=self.days[self.i+10]] for n,f in self.tables.items()}
        frame,_=self.build();row=frame.iloc[0]
        self.assertTrue(pd.isna(row.event_suspended_any_20_v2));self.assertTrue(pd.isna(row.planned_open_return_candidate_v2))


if __name__=='__main__':unittest.main()
