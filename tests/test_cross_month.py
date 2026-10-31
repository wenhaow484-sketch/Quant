"""跨月窗口按市场日历、特殊证券删失、可用时间与快照回滚。"""
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import test_market_month as fixtures
from quant_core.cross_month import build_cross_month,window_plan,training_mask,FEATURE_COLUMNS
from quant_core.cross_storage import publish_cross_month,query_cross_month,core_reference,read_core_reference
from quant_core.bulk_month import load_month_plan
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate


class CrossMonthTests(unittest.TestCase):
    def setUp(self):
        self.calendar=fixtures.MonthProvider.days('2023-01-01','2023-12-31')
        days=self.calendar[(self.calendar>='2023-05-01')&(self.calendar<='2023-07-31')]
        self.codes=['000001.SZ','000002.SZ','002411.SZ']
        base=pd.DataFrame([(c,d,10*(1.01**i)) for c in self.codes for i,d in enumerate(days)],columns=['stock_code','trade_date','close_post'])
        self.prices=base.assign(raw_batch_id=lambda f:f.trade_date.dt.strftime('%Y%m')+'-post')
        status=base[['stock_code','trade_date']].copy()
        status['is_suspended']=status.stock_code.eq('000002.SZ')&status.trade_date.eq('2023-06-15')
        status['is_st']=status.stock_code.eq('002411.SZ')
        self.state=status
        self.universe=status.assign(entry_candidate=~status.is_suspended,identity_warning=False)
        self.plain=base.drop(columns='close_post').assign(raw_batch_id=lambda f:f.trade_date.dt.strftime('%Y%m')+'-plain')
        self.versions=[{'period':p,'publication_id':'synthetic-'+p} for p in ('2023-05','2023-06','2023-07')]

    def build(self,*,prices=None,versions=None,listed=None,delisted=None,universe=None,state=None,calendar=None):
        return build_cross_month({'universe':self.universe if universe is None else universe,
            'daily_prices':self.plain,'adjusted_close':self.prices if prices is None else prices,
            'status_daily':self.state if state is None else state},self.calendar if calendar is None else calendar,
            target_period='2023-06',source_versions=self.versions if versions is None else versions,
            listed=listed,delisted=delisted)

    def row(self,frame,day,code='000001.SZ'):
        return frame.loc[frame.stock_code.eq(code)&frame.trade_date.eq(day)].iloc[0]

    def test_may_and_july_cover_all_required_june_market_windows(self):
        plan=window_plan(self.calendar,'2023-06')
        self.assertEqual(plan['required_first_trade_day'],'20230504')
        self.assertEqual(plan['required_last_trade_day'],'20230728')
        self.assertTrue(plan['market_calendar_complete_for_requested_windows'])
        self.assertEqual(plan['required_months'],['2023-05','2023-06','2023-07'])

    def test_five_ten_twenty_returns_use_exact_market_positions(self):
        frame,report=self.build()
        row=self.row(frame,'2023-06-01')
        for h in (5,10,20):self.assertAlmostEqual(row['mom_'+str(h)],1.01**h-1)
        for h in (5,20):self.assertAlmostEqual(row['label_'+str(h)],1.01**h-1)
        self.assertEqual(row.label_end_date_20,pd.Timestamp('2023-07-03'))
        self.assertFalse(frame.research_ready.any())
        self.assertEqual(len(frame),60)

    def test_missing_bar_does_not_shift_window_to_the_next_stock_record(self):
        prices=self.prices.loc[~(self.prices.stock_code.eq('000001.SZ')&self.prices.trade_date.eq('2023-06-06'))]
        frame,_=self.build(prices=prices)
        row=self.row(frame,'2023-06-01')
        self.assertTrue(pd.isna(row.label_5));self.assertEqual(row.label_status_5,'missing_or_invalid_price')
        self.assertEqual(row.label_end_date_5,pd.Timestamp('2023-06-08'))

    def test_suspension_windows_remain_null_and_positions_retained(self):
        frame,_=self.build()
        row=self.row(frame,'2023-06-15','000002.SZ')
        self.assertFalse(row.entry_candidate);self.assertTrue(row.keep_existing_position)
        self.assertTrue(pd.isna(row.mom_5));self.assertEqual(row.label_status_5,'origin_suspended')
        self.assertEqual(self.row(frame,'2023-06-12','000002.SZ').label_status_5,'suspension_in_label_window')
        self.assertEqual(self.row(frame,'2023-06-20','000002.SZ').momentum_status_5,'historical_suspension')
        self.assertEqual(len(frame),60)

    def test_ipo_history_is_null_instead_of_filled_or_dropped(self):
        frame,_=self.build(listed={'000001.SZ':'2023-06-12'})
        row=self.row(frame,'2023-06-12')
        self.assertTrue(pd.isna(row.mom_20));self.assertEqual(row.momentum_status_20,'insufficient_listing_history')
        self.assertEqual(len(frame),60)

    def test_future_delisting_censors_labels_but_cannot_change_features_or_entry(self):
        original,_=self.build()
        revised,_=self.build(delisted={'002411.SZ':'2023-07-12'})
        pd.testing.assert_frame_equal(original[['mom_5','mom_10','mom_20','entry_candidate']],revised[['mom_5','mom_10','mom_20','entry_candidate']])
        row=self.row(revised,'2023-06-30','002411.SZ')
        self.assertTrue(pd.isna(row.label_20));self.assertEqual(row.label_status_20,'delisted_before_horizon')
        self.assertEqual(len(revised),60)

    def test_future_price_change_never_changes_any_current_feature(self):
        original,_=self.build()
        prices=self.prices.copy();prices.loc[prices.trade_date>='2023-07-01','close_post']*=3
        revised,_=self.build(prices=prices)
        pd.testing.assert_frame_equal(original[list(FEATURE_COLUMNS)+['entry_candidate']],revised[list(FEATURE_COLUMNS)+['entry_candidate']])
        self.assertNotEqual(original.label_20.iloc[0],revised.label_20.iloc[0])
        self.assertFalse(any('label' in c for c in FEATURE_COLUMNS))

    def test_unknown_status_and_identity_remain_explicit(self):
        state=self.state.copy();state['is_suspended']=state.is_suspended.astype('boolean')
        state.loc[state.stock_code.eq('000001.SZ')&state.trade_date.eq('2023-06-06'),'is_suspended']=pd.NA
        universe=self.universe.copy();universe.loc[universe.stock_code.eq('000002.SZ'),'identity_warning']=True
        frame,_=self.build(state=state,universe=universe)
        self.assertEqual(self.row(frame,'2023-06-01').label_status_5,'unknown_window_status')
        row=self.row(frame,'2023-06-01','000002.SZ')
        self.assertFalse(row.entry_candidate);self.assertEqual(row.momentum_status_20,'historical_identity_conflict')

    def test_after_close_features_require_next_session_and_labels_purge_boundaries(self):
        frame,_=self.build()
        row=self.row(frame,'2023-06-01')
        self.assertEqual(str(row.feature_available_at),'2023-06-01 15:01:00+08:00')
        self.assertEqual(str(row.earliest_decision_at),'2023-06-02 09:30:00+08:00')
        single=frame.loc[frame.stock_code.eq('000001.SZ')&frame.trade_date.eq('2023-06-01')]
        self.assertFalse(training_mask(single,'2023-06-08 09:30',5).iloc[0])
        self.assertTrue(training_mask(single,'2023-06-08 16:00',5).iloc[0])
        self.assertFalse(training_mask(single,'2023-06-30',20).iloc[0])

    def test_absent_context_months_keep_all_anchor_samples_with_null_reasons(self):
        for name in ('prices','plain','state','universe'):
            frame=getattr(self,name);setattr(self,name,frame.loc[frame.trade_date.dt.month.eq(6)].copy())
        result,report=self.build(versions=[self.versions[1]])
        self.assertEqual(len(result),60)
        self.assertTrue(result.mom_20.isna().all());self.assertTrue(result.label_20.isna().all())
        self.assertEqual(report['missing_context_months'],['2023-05','2023-07'])
        self.assertFalse(report['ready_for_training'])

    def test_duplicate_snapshot_or_business_keys_are_rejected(self):
        with self.assertRaises(ValueError):self.build(versions=self.versions+[self.versions[0]])
        with self.assertRaises(ValueError):self.build(prices=pd.concat([self.prices,self.prices.iloc[:1]]))

    def test_calendar_boundary_reports_sessions_needed_without_inventing_dates(self):
        truncated=self.calendar[self.calendar>='2023-06-01']
        plan=window_plan(truncated,'2023-06')
        self.assertEqual(plan['calendar_left_sessions_missing'],20)
        frame,_=self.build(calendar=truncated)
        self.assertTrue(frame.mom_20.isna().all())

    def test_calendar_version_is_part_of_per_row_source_identity(self):
        first,report1=self.build()
        calendar=self.calendar.difference(pd.to_datetime(['2023-01-03']))
        second,report2=self.build(calendar=calendar)
        pd.testing.assert_series_equal(first.mom_20,second.mom_20)
        self.assertNotEqual(report1['calendar_version'],report2['calendar_version'])
        self.assertFalse(first.source_bundle_id.eq(second.source_bundle_id).any())

    @patch('quant_core.cross_storage.require_bridge')
    def test_mart_publication_is_immutable_idempotent_and_rolls_back_views(self,_verification):
        fixture=fixtures.MarketMonthTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        frame,report=self.build();settings=fixture.settings
        # 此测试只隔离验证发布事务；独立证据门由test_cross_bridge覆盖。
        report['bridge_target_symbols']=self.codes
        first=publish_cross_month(settings,frame,report)
        second=publish_cross_month(settings,frame,report)
        self.assertEqual(first['publication_id'],second['publication_id'])
        self.assertFalse(second['new_publication'])
        query=query_cross_month(settings,'2023-06','SELECT count(*) n FROM cross_mart.dataset',publication_id=first['publication_id'])
        self.assertEqual(query.iloc[0].n,60)
        changed=frame.copy();changed.loc[0,'mom_5']=99.
        def interrupt():raise RuntimeError('synthetic_before_commit')
        with self.assertRaises(RuntimeError):publish_cross_month(settings,changed,report,before_commit=interrupt)
        query=query_cross_month(settings,'2023-06','SELECT max(mom_5) n FROM cross_mart.dataset',publication_id=first['publication_id'])
        self.assertLess(query.iloc[0].n,1)

    def test_explicit_core_reference_rejects_hash_tampering(self):
        fixture=fixtures.MarketMonthTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        _,path=fixture.plan();run=fixture.execute(path)
        plan,pool=load_month_plan(fixture.settings,run['price_plan_path'])
        publication=publish_month_candidate(fixture.settings,*build_month_candidate(fixture.settings,plan,pool))
        ref=core_reference(fixture.settings,plan,publication['publication_id'])
        self.assertEqual(ref['period'],'2023-05')
        ref['manifest']['sha256']='invalid'
        with self.assertRaises(ValueError):read_core_reference(fixture.settings,ref)


if __name__=='__main__':unittest.main()
