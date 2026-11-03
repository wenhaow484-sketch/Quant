"""合成代码切换窗口：独立位置/价格复算、身份证据门及旧算法兼容。"""
import copy
import unittest

import numpy as np
import pandas as pd

from quant_core.cross_month import build_cross_month,IDENTITY_POLICY
from quant_core.open_returns import build_open_labels,experiment_spec,experiment_masks
from quant_core.return_identity import identity_tables


class ReturnIdentityTests(unittest.TestCase):
    def setUp(self):
        # 合成市场日历，不将周一到周五假定为真实交易所日历。
        self.days=pd.bdate_range('2024-12-02','2025-04-30')
        rows=[]
        for n,day in enumerate(self.days):
            for case in (True,False):
                code=('300114.SZ' if day<pd.Timestamp('2025-02-17') else '302132.SZ') if case else '000001.SZ'
                period=day.strftime('%Y-%m');rid={'2024-12':'dec','2025-01':'jan','2025-02':'feb'}.get(period)
                rows.append((code,day,100+2*n if case else 80+3*n,
                    'SZSE:300114' if case and day<pd.Timestamp('2025-02-17') else code,rid if case else None))
        price=pd.DataFrame(rows,columns=['stock_code','trade_date','close_post','security_id','identity_resolution_id'])
        universe=price.drop(columns='close_post').assign(is_st=False,is_suspended=False,identity_warning=False,entry_candidate=True)
        self.tables={'universe':universe,'status_daily':universe.copy(),
            'adjusted_close':price.assign(raw_batch_id='synthetic-post'),
            'daily_prices':price.drop(columns='close_post').assign(raw_batch_id='synthetic-plain')}
        self.sources=[{'period':p,'publication_id':'synthetic-'+p} for p in ('2024-12','2025-01','2025-02','2025-03','2025-04')]
        # 纯算法测试的已验证输入替身；真实storage必须先重读官方原件和四份价态证据。
        self.evidence={'old_code':'300114.SZ','new_code':'302132.SZ','security_id':'SZSE:300114','effective_date':'2025-02-17',
            'period_evidence':{'2024-12':'dec','2025-01':'jan','2025-02':'feb'},'transition_evidence':'feb','references':[{'synthetic':True}]}
        self.coverage=[{'periods':[a['period'],b['period']],'symbols':['000001.SZ','300114.SZ','302132.SZ']}
            for a,b in zip(self.sources,self.sources[1:])]

    def features(self,evidence=True,tables=None):
        return build_cross_month(self.tables if tables is None else tables,self.days,target_period='2025-02',source_versions=self.sources,
            identity_evidence=self.evidence if evidence is True else evidence if evidence else None)

    def labels(self,tables=None,evidence=None):
        evidence=self.evidence if evidence is None else evidence
        features,_=self.features(evidence=evidence,tables=tables)
        data=self.tables if tables is None else tables
        opened={'universe':data['universe'],'status_daily':data['status_daily'],
            'post_open':data['adjusted_close'].rename(columns={'close_post':'open_post'}).assign(open_post_verified=True)}
        return build_open_labels(features,opened,self.days,target_period='2025-02',source_versions=self.sources,
            bridge_coverage=self.coverage,identity_evidence=evidence)

    def row(self,frame,date):
        code='300114.SZ' if pd.Timestamp(date)<pd.Timestamp('2025-02-17') else '302132.SZ'
        return frame.loc[frame.stock_code.eq(code)&frame.trade_date.eq(date)].iloc[0]

    def test_momentum_crosses_verified_code_change_without_changing_trade_code_or_rows(self):
        frame,report=self.features();legacy,_=self.features(evidence=False)
        self.assertEqual(report['policy_version'],IDENTITY_POLICY)
        self.assertEqual(len(frame),len(legacy));self.assertFalse(frame.duplicated(['security_id','trade_date']).any())
        for date in ('2025-02-17','2025-02-18','2025-02-28'):
            row=self.row(frame,date);n=self.days.get_loc(pd.Timestamp(date))
            self.assertEqual(row.stock_code,'302132.SZ');self.assertEqual(row.security_id,'SZSE:300114')
            for h in (5,10,20):self.assertAlmostEqual(row['mom_'+str(h)],(100+2*n)/(100+2*(n-h))-1)
        self.assertTrue(pd.isna(self.row(legacy,'2025-02-17').mom_20))
        # 正常证券逐字段不变；不是通过扩大整个市场收益口径修复单例。
        fields=['stock_code','trade_date','mom_5','mom_10','mom_20','entry_candidate']
        pd.testing.assert_frame_equal(frame.loc[frame.stock_code.eq('000001.SZ'),fields].reset_index(drop=True),
            legacy.loc[legacy.stock_code.eq('000001.SZ'),fields].reset_index(drop=True))

    def test_open_labels_independently_use_market_offsets_on_both_sides_of_switch(self):
        frame,_=self.labels()
        for date in ('2025-02-03','2025-02-13','2025-02-14','2025-02-17','2025-02-28'):
            row=self.row(frame,date);n=self.days.get_loc(pd.Timestamp(date))
            self.assertEqual(row.label_open_post_entry_date,self.days[n+1])
            for h in (5,10,20):
                self.assertEqual(row['label_open_post_exit_date_'+str(h)],self.days[n+h+1])
                self.assertAlmostEqual(row['label_open_post_'+str(h)],(100+2*(n+h+1))/(100+2*(n+1))-1)

    def test_unverified_bare_security_id_cannot_enable_cross_code_returns(self):
        evidence=copy.deepcopy(self.evidence);evidence['transition_evidence']=None
        frame,_=self.features(evidence=evidence)
        self.assertTrue(pd.isna(self.row(frame,'2025-02-17').mom_20))
        evidence['period_evidence']['2025-01']='unrelated'
        with self.assertRaisesRegex(ValueError,'证据'):self.features(evidence=evidence)

    def test_same_identity_duplicate_or_wrong_effective_code_is_rejected(self):
        tables=copy.deepcopy(self.tables)
        duplicate=tables['universe'].loc[lambda f:f.stock_code.eq('302132.SZ')].iloc[[0]].copy()
        duplicate['stock_code']='300114.SZ';duplicate['security_id']='SZSE:300114'
        tables['universe']=pd.concat([tables['universe'],duplicate],ignore_index=True)
        with self.assertRaises(ValueError):identity_tables(tables,self.evidence)

    def test_bridge_must_cover_each_actual_code_of_stable_identity(self):
        original=copy.deepcopy(self.coverage)
        for item in self.coverage:item['symbols']=['000001.SZ','302132.SZ']
        frame,_=self.labels();row=self.row(frame,'2025-02-13')
        self.assertEqual(row.label_open_post_status_20,'unverified_open_post_bridge')
        self.coverage=original
        self.assertTrue(self.row(self.labels()[0],'2025-02-13').label_open_post_valid_20)

    def test_future_suspension_or_ST_never_changes_T_entry_or_features(self):
        original,_=self.labels();tables=copy.deepcopy(self.tables)
        future=tables['status_daily'].trade_date.eq('2025-02-20')
        tables['status_daily'].loc[future,'is_st']=True
        tables['status_daily'].loc[future,'is_suspended']=True
        revised,_=self.labels(tables=tables)
        a=self.row(original,'2025-02-13');b=self.row(revised,'2025-02-13')
        self.assertTrue(b.entry_candidate);self.assertEqual(a.mom_20,b.mom_20)
        self.assertTrue(b.label_open_post_valid_20)  # 持仓短暂停牌、端点恢复，仍只是价格收益。

    def test_identity_labels_still_purge_actual_maturity_at_split(self):
        frame,_=self.labels()
        for h in (5,10,20):
            spec=experiment_spec(horizon=h,horizons=[5,10,20],feature_version='synthetic-identity-v2',
                train_start='2025-02-01',validation_start='2025-03-01',test_start='2025-03-15',test_end='2025-04-01',model_parameters={})
            selected=frame.loc[experiment_masks(frame,spec)['train']]
            self.assertTrue(selected['label_open_post_available_at_'+str(h)].lt(pd.Timestamp(spec['validation_start'])).all())

    def test_identity_version_publishes_and_queries_without_changing_legacy_readers(self):
        import test_market_month as fixtures
        from quant_core.open_returns_storage import publish_open_mart,query_open_mart
        from quant_core.research_storage import _digest
        f=fixtures.MarketMonthTests();f.setUp();self.addCleanup(f.doCleanups)
        frame,report=self.labels();report.update(features_unchanged=True,frame_fingerprint=_digest(frame))
        first=publish_open_mart(f.settings,frame,report)
        self.assertEqual(first,publish_open_mart(f.settings,frame,report))
        row=query_open_mart(f.settings,first,'SELECT count(*) AS n,count(DISTINCT security_id) AS identities FROM open_mart.dataset').iloc[0]
        self.assertEqual(row.n,len(frame));self.assertEqual(row.identities,2)
        self.assertFalse(frame.research_ready.any())


if __name__=='__main__':unittest.main()
