"""合成市场日历、可配置周期、价格口径、缺失偏差与时间切分；禁止真实请求。"""
import copy
import unittest

import numpy as np
import pandas as pd

import test_cross_month as legacy
from quant_core.open_returns import (build_open_labels,window_requirements,checked_horizons,
    experiment_spec,experiment_masks,FEATURES)


class OpenReturnTests(unittest.TestCase):
    def setUp(self):
        self.f=legacy.CrossMonthTests();self.f.setUp()
        self.base,_=self.f.build()
        self.tables={'universe':self.f.universe.copy(),'status_daily':self.f.state.copy(),
            'post_open':self.f.prices.rename(columns={'close_post':'open_post'}).assign(open_post_verified=True)}
        self.coverage=[{'periods':['2023-05','2023-06'],'symbols':self.f.codes},
                       {'periods':['2023-06','2023-07'],'symbols':self.f.codes}]

    def build(self,**kwargs):
        return build_open_labels(kwargs.pop('features',self.base),kwargs.pop('tables',self.tables),self.f.calendar,
            target_period='2023-06',source_versions=self.f.versions,bridge_coverage=kwargs.pop('bridge_coverage',self.coverage),**kwargs)

    def row(self,frame,day='2023-06-01',code='000001.SZ'):return self.f.row(frame,day,code)

    def test_single_formula_accepts_five_ten_twenty_fifteen_and_thirty(self):
        frame,report=self.build(horizons=[5,10,15,20,30])
        for h in (5,10,15,20,30):
            row=self.row(frame);self.assertAlmostEqual(row['label_open_post_'+str(h)],1.01**h-1)
            position=self.f.calendar.get_loc(pd.Timestamp('2023-06-01'))
            self.assertEqual(row['label_open_post_exit_date_'+str(h)],self.f.calendar[position+h+1])
            self.assertEqual(row.label_open_post_entry_date,self.f.calendar[position+1])
        self.assertEqual(report['horizons'],[5,10,15,20,30]);self.assertEqual(len(frame),len(self.base))
        self.assertNotIn('label_20',frame)

    def test_short_suspension_inside_holding_window_keeps_price_return(self):
        frame,_=self.build();row=self.row(frame,'2023-06-12','000002.SZ')
        self.assertTrue(row.label_open_post_valid_5);self.assertTrue(row.entry_candidate)
        self.assertTrue(pd.isna(self.row(self.base,'2023-06-12','000002.SZ').label_5))

    def test_entry_and_exit_suspension_never_shift_to_next_quoted_stock_bar(self):
        frame,_=self.build()
        entry=self.row(frame,'2023-06-14','000002.SZ');exit=self.row(frame,'2023-06-07','000002.SZ')
        self.assertEqual(entry.label_open_post_status_5,'entry_suspended')
        self.assertEqual(exit.label_open_post_status_5,'planned_exit_suspended')
        self.assertEqual(exit.label_open_post_exit_date_5,pd.Timestamp('2023-06-15'))
        self.assertTrue(pd.isna(exit.label_open_post_5));self.assertTrue(exit.entry_candidate)

    def test_future_ST_or_delisting_does_not_change_T_features_or_candidate(self):
        first,_=self.build();tables=copy.deepcopy(self.tables)
        tables['status_daily'].loc[tables['status_daily'].trade_date>='2023-07-01','is_st']=True
        second,report=self.build(tables=tables,delisted={'002411.SZ':'2023-07-12'})
        pd.testing.assert_frame_equal(first[list(FEATURES)+['entry_candidate']],second[list(FEATURES)+['entry_candidate']])
        normal=self.row(second,'2023-06-30');self.assertTrue(normal.label_open_post_valid_5)
        retired=self.row(second,'2023-06-30','002411.SZ')
        self.assertEqual(retired.label_open_post_status_20,'delisted_by_planned_exit')
        self.assertTrue(pd.isna(retired.label_open_post_20));self.assertEqual(len(second),len(first))
        self.assertGreater(report['horizon_statistics']['20']['segments']['known_delisted_by_exit']['missing'],0)

    def test_missing_or_unverified_open_remains_null_without_imputation(self):
        tables=copy.deepcopy(self.tables)
        mask=tables['post_open'].stock_code.eq('000001.SZ')&tables['post_open'].trade_date.eq('2023-06-09')
        tables['post_open'].loc[mask,'open_post']=np.nan
        frame,_=self.build(tables=tables)
        self.assertEqual(self.row(frame).label_open_post_status_5,'missing_or_invalid_open_post')
        tables['post_open'].loc[mask,'open_post']=10.;tables['post_open'].loc[mask,'open_post_verified']=False
        frame,_=self.build(tables=tables)
        self.assertEqual(self.row(frame).label_open_post_status_5,'unverified_open_post')

    def test_bridge_permission_is_per_security_and_per_exact_boundary(self):
        frame,_=self.build(bridge_coverage=[{'periods':['2023-06','2023-07'],'symbols':['000001.SZ']}])
        self.assertTrue(self.row(frame,'2023-06-30').label_open_post_valid_5)
        self.assertEqual(self.row(frame,'2023-06-28','000002.SZ').label_open_post_status_5,'unverified_open_post_bridge')
        self.assertTrue(self.row(frame).label_open_post_valid_5)

    def test_IPO_feature_history_remains_invalid_but_labels_and_row_are_preserved(self):
        base,_=self.f.build(listed={'000001.SZ':'2023-06-12'})
        frame,_=self.build(features=base)
        row=self.row(frame,'2023-06-12')
        self.assertFalse(row.features_valid);self.assertTrue(pd.isna(row.mom_20))
        self.assertTrue(row.label_open_post_valid_5);self.assertEqual(len(frame),len(base))

    def test_future_identity_and_unknown_state_only_censor_label_not_current_candidate(self):
        tables=copy.deepcopy(self.tables);part=tables['universe']
        part.loc[part.stock_code.eq('000001.SZ')&part.trade_date.eq('2023-06-09'),'identity_warning']=True
        base,_=self.f.build(universe=part)
        frame,_=self.build(tables=tables,features=base)
        row=self.row(frame);self.assertTrue(row.entry_candidate)
        self.assertEqual(row.label_open_post_status_5,'historical_identity_conflict')
        tables=copy.deepcopy(self.tables);state=tables['status_daily'];state['is_suspended']=state.is_suspended.astype('boolean')
        state.loc[state.stock_code.eq('000001.SZ')&state.trade_date.eq('2023-06-09'),'is_suspended']=pd.NA
        base,_=self.f.build(state=state)
        frame,_=self.build(tables=tables,features=base);self.assertEqual(self.row(frame).label_open_post_status_5,'unknown_window_status')

    def test_configured_maximum_window_includes_extra_open_offset_and_new_month(self):
        ordinary=window_requirements(self.f.calendar,'2023-06')
        self.assertEqual(ordinary['required_last_trade_day'],'20230731')
        longer=window_requirements(self.f.calendar,'2023-06',horizons=[5,10,20,30])
        self.assertIn('2023-08',longer['required_months']);self.assertEqual(longer['maximum_exit_offset'],31)
        annual=pd.bdate_range('2023-12-01','2024-03-31')
        cross=window_requirements(annual,'2024-01',horizons=[30])
        self.assertIn('2023-12',cross['required_months']);self.assertIn('2024-03',cross['required_months'])

    def test_single_primary_target_matures_before_each_time_split(self):
        frame,_=self.build()
        masks={}
        for h in (5,10,20):
            spec=experiment_spec(horizon=h,horizons=[5,10,20],feature_version='synthetic-v1',train_start='2023-06-01',
                validation_start='2023-07-01',test_start='2023-07-15',test_end='2023-08-01',model_parameters={'max_depth':3})
            masks[h]=experiment_masks(frame,spec)
            self.assertEqual(spec['feature_columns'],list(FEATURES))
            selected=frame.loc[masks[h]['train']]
            self.assertTrue(selected['label_open_post_available_at_'+str(h)].lt(pd.Timestamp(spec['validation_start'])).all())
        self.assertGreater(masks[5]['train'].sum(),masks[20]['train'].sum())
        self.assertFalse((masks[5]['train']&masks[5]['validation']).any())
        with self.assertRaises(ValueError):experiment_spec(horizon=[5,20],horizons=[5,20],feature_version='v',train_start='2023-01-01',validation_start='2023-02-01',test_start='2023-03-01',test_end='2023-04-01',model_parameters={})

    def test_invalid_horizons_duplicate_keys_and_future_columns_are_rejected_or_excluded(self):
        for values in ([True,5],[5,5],[0,5],[5.5],[]):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):checked_horizons(values)
        base=self.base.assign(future_terminal_return=9.,future_event=True)
        frame,_=self.build(features=base)
        self.assertNotIn('future_terminal_return',frame);self.assertNotIn('future_event',frame)
        with self.assertRaises(ValueError):self.build(features=pd.concat([self.base,self.base.iloc[:1]],ignore_index=True))

    def test_independent_mart_snapshot_is_idempotent_and_query_cannot_write(self):
        import test_market_month as fixtures
        from quant_core.open_returns_storage import publish_open_mart,query_open_mart
        from quant_core.research_storage import _digest
        f=fixtures.MarketMonthTests();f.setUp();self.addCleanup(f.doCleanups)
        frame,report=self.build();report.update(features_unchanged=True,frame_fingerprint=_digest(frame))
        first=publish_open_mart(f.settings,frame,report);second=publish_open_mart(f.settings,frame,report)
        self.assertEqual(first,second)
        saved=query_open_mart(f.settings,first,'SELECT count(*) AS n, count(label_open_post_20) AS labels FROM open_mart.dataset').iloc[0]
        self.assertEqual(saved.n,len(frame));self.assertEqual(saved.labels,report['horizon_statistics']['20']['valid'])
        changed=frame.copy();changed['label_open_post_20']=0.
        with self.assertRaises(ValueError):publish_open_mart(f.settings,changed,report)
        with self.assertRaises(ValueError):query_open_mart(f.settings,first,'DELETE FROM open_mart.dataset')
