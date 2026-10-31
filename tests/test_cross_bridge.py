"""独立价格/收益对照、证据发布门和真实预算路径的离线故障测试。"""
import copy
import unittest
from unittest.mock import patch

import pandas as pd

import test_market_month as fixtures
from quant_core.cross_adjustment import compare_adjusted_bridge
from quant_core.cross_bridge import BridgeSession,make_bridge_plan,require_bridge
from quant_core.cross_storage import core_reference,publish_cross_month
from quant_core.bulk_month import load_month_plan,month_settings,fingerprint
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate
from quant_core.bulk_month_runner import MonthSession
from quant_core.bulk_tasks import TaskStore
from quant_core.lake import Lake
from quant_core.market_month import immutable_report,file_reference
from quant_core.month_lifecycle import quarantined_delisting_keys,lifecycle_addendum


class AdjustmentTests(unittest.TestCase):
    def setUp(self):
        self.days=pd.bdate_range('2023-05-04','2023-06-30')
        self.prices=pd.DataFrame([('000001.SZ',d,10*1.01**i) for i,d in enumerate(self.days)],
            columns=['stock_code','trade_date','close_post'])
        self.probe=self.prices.rename(columns={'stock_code':'symbol','trade_date':'date','close_post':'close'})

    def test_equal_price_and_full_market_returns(self):
        report=compare_adjusted_bridge(self.prices,self.probe,self.days)
        self.assertTrue(report['pass']);self.assertEqual(report['equal_price_keys'],len(self.prices))
        self.assertTrue(all(r['cross_boundary_pairs']>0 for r in report['returns']))

    def test_uniform_multiplier_does_not_change_returns_or_modify_inputs(self):
        other=self.probe.assign(close=self.probe.close*3.)
        report=compare_adjusted_bridge(self.prices,other,self.days)
        self.assertTrue(report['pass']);self.assertEqual(report['changed_scale_codes'],1)
        self.assertEqual(self.prices.iloc[0].close_post,10.)

    def test_different_month_scales_block_the_bridge(self):
        other=self.probe.copy();other.loc[other.date.ge('2023-06-01'),'close']*=3.
        report=compare_adjusted_bridge(self.prices,other,self.days)
        self.assertFalse(report['pass']);self.assertEqual(report['nonuniform_codes'],1)
        self.assertTrue(any(r['max_abs_return_diff']>1 for r in report['returns']))

    def test_nonuniform_revision_cannot_be_normalized_away(self):
        other=self.probe.copy();other.loc[20,'close']*=1.02
        self.assertFalse(compare_adjusted_bridge(self.prices,other,self.days)['pass'])

    def test_missing_or_extra_keys_block_instead_of_silently_intersecting(self):
        self.assertEqual(compare_adjusted_bridge(self.prices,self.probe.iloc[1:],self.days)['status'],'FAIL_KEY_COVERAGE')
        self.assertEqual(compare_adjusted_bridge(self.prices.iloc[1:],self.probe,self.days)['extra_keys'],1)

    def test_duplicate_key_and_calendar_hole_are_not_accepted(self):
        with self.assertRaises(ValueError):compare_adjusted_bridge(self.prices,pd.concat([self.probe,self.probe.iloc[:1]]),self.days)
        with self.assertRaises(ValueError):compare_adjusted_bridge(self.prices,self.probe,self.days.delete(2))

    def test_short_ipo_is_compared_but_has_no_manufactured_twenty_day_return(self):
        short=self.prices.iloc[-6:].assign(stock_code='000002.SZ')
        prices=pd.concat([self.prices,short]);probe=prices.rename(columns={'stock_code':'symbol','trade_date':'date','close_post':'close'})
        report=compare_adjusted_bridge(prices,probe,self.days)
        self.assertTrue(report['pass']);self.assertEqual(report['stock_count'],2)
        self.assertEqual(report['returns'][-1]['codes_with_pairs'],1)


class EvidenceAndRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.MarketMonthTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.settings=self.fixture.settings

    def ref(self,prefix,value):return file_reference(self.settings,immutable_report(self.settings,prefix,value))

    def evidence(self):
        refs=[{'period':p,'publication_id':p} for p in ('2023-05','2023-06','2023-07')]
        results=[]
        for pair in (refs[:2],refs[1:]):
            results.append(self.ref('synthetic_bridge',{'status':'PASS','pass':True,'plan':{'source_versions':pair,'symbols':['000001.SZ'],
                'start':'20230504' if pair[0]['period']=='2023-05' else '20230601','end':'20230630' if pair[0]['period']=='2023-05' else '20230728',
                'calendar_reference':self.fixture.caches['calendar']},
                'tasks':[{'status':'COMPLETED','params':{'symbol':['000001.SZ']},'quality':{'pass':True,'bridge':{'pass':True}}}]}))
        bundle=self.ref('synthetic_bundle',{'kind':'adjusted_bridge_bundle_v1','source_versions':refs,'results':results})
        days=fixtures.MonthProvider.days('2023-01-01','2023-12-31')
        return {'source_versions':refs,'target_period':'2023-06','calendar_version':fingerprint(days.strftime('%Y%m%d').tolist()),
            'bridge_target_symbols':['000001.SZ'],'adjustment_bridge_reference':bundle}

    def test_gate_requires_both_boundaries_all_target_codes_and_exact_versions(self):
        good=self.evidence();require_bridge(self.settings,good)
        bad=copy.deepcopy(good);bad['bridge_target_symbols'].append('000002.SZ')
        with self.assertRaises(ValueError):require_bridge(self.settings,bad)
        bad=copy.deepcopy(good);bad['source_versions'][0]['publication_id']='revised'
        with self.assertRaises(ValueError):require_bridge(self.settings,bad)
        bad=copy.deepcopy(good);bad.pop('adjustment_bridge_reference')
        with self.assertRaises(ValueError):require_bridge(self.settings,bad)

    def test_publisher_blocks_unverified_multi_month_before_writing_files(self):
        frame=pd.DataFrame({'stock_code':['000001.SZ'],'trade_date':pd.to_datetime(['2023-06-01']),'research_ready':False})
        report={'structural_pass':True,'research_ready':False,'rows':1,'target_period':'2023-06',
            'source_versions':[{'period':'2023-05'},{'period':'2023-06'}],'bridge_target_symbols':['000001.SZ']}
        with self.assertRaises(ValueError):publish_cross_month(self.settings,frame,report)
        self.assertFalse((self.settings.state/'cross_month_202306.duckdb').exists())
        self.assertFalse((self.settings.mart/'candidate/cross_month_202306').exists())

    def test_official_delisting_only_quarantines_zero_activity_outside_frozen_pool(self):
        frame=pd.DataFrame({'symbol':['688555.SH']*3,'date':['20230706','20230707','20230710'],
                            'volume':[0.,0.,100.],'amount':[0.,0.,100.]})
        pool=pd.DataFrame({'stock_code':['688555.SH'],'trade_date':pd.to_datetime(['2023-07-06'])})
        facts=[{'stock_code':'688555.SH','kind':'delisted','date':'2023-07-07'}]
        self.assertEqual(quarantined_delisting_keys(frame,pool,facts).tolist(),[False,True,False])
        self.assertFalse(quarantined_delisting_keys(frame,pool,[]).any())
        pool=pd.concat([pool,pd.DataFrame({'stock_code':['688555.SH'],'trade_date':pd.to_datetime(['2023-07-07'])})])
        self.assertFalse(quarantined_delisting_keys(frame,pool,facts).any())

    def test_month_reuses_failed_raw_only_after_explicit_official_quarantine(self):
        from quant_core.market_month import run_market_month
        _,path=self.fixture.plan(7)
        prepared=self.fixture.execute(path,max_calls=9)
        parent,pool=load_month_plan(self.settings,prepared['price_plan_path'])
        def extra(method,params,frame,number):
            if method=='get_stock_daily' and '002411.SZ' in params['symbol']:
                row=frame.iloc[:1].copy();row['symbol']='002411.SZ';row['date']='20230712'
                row['trade_status']=1;row['volume']=0.;row['amount']=0.
                return pd.concat([frame,row],ignore_index=True)
            return frame
        provider=fixtures.MonthProvider(extra)
        failed=run_market_month(self.settings,path,max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertIn('data_quality',failed['prices']['stopped_reason'])
        self.assertEqual(len(provider.calls),1)
        reference=self.ref('synthetic_lifecycle',{'kind':'month_lifecycle_addendum_v1','campaign':parent['campaign'],
            'parent_price_plan_hash':parent['fingerprint'],'facts_used':[{'kind':'delisted','stock_code':'002411.SZ',
            'date':'2023-07-12','source_url':'https://example.test/issuer','evidence_note':'synthetic official fact'}]})
        recovered=run_market_month(self.settings,path,max_new_calls=40,authorize_new_requests=True,
            provider_factory=lambda:provider,lifecycle_evidence=reference)
        self.assertIsNone(recovered['prices']['stopped_reason'])
        tables,report=build_month_candidate(self.settings,parent,pool)
        self.assertTrue(report['structural_pass']);self.assertEqual(report['lifecycle_addendum'],reference)
        self.assertEqual(report['outside_candidate_keys']['get_stock_daily'],[['002411.SZ','20230712']])
        self.assertEqual(len(tables['daily_prices']),len(pool))

    def test_addendum_is_persistent_and_cannot_change_plan_or_overwrite_evidence(self):
        plan,_=self.fixture.plan();parent=plan|{'fingerprint':'frozen-price'}
        value={'kind':'month_lifecycle_addendum_v1','campaign':parent['campaign'],'parent_price_plan_hash':'frozen-price',
            'facts_used':[{'kind':'delisted','stock_code':'688555.SH','date':'2023-07-07','source_url':'https://example.test/issuer',
                           'evidence_note':'synthetic only'}]}
        reference=self.ref('synthetic_lifecycle',value)
        with Lake(month_settings(self.settings,parent)) as lake:
            lifecycle_addendum(self.settings,parent,lake.con,reference)
            self.assertEqual(lifecycle_addendum(self.settings,parent,lake.con)[1],reference)
            changed=self.ref('synthetic_lifecycle',value|{'note':'second'})
            with self.assertRaises(ValueError):lifecycle_addendum(self.settings,parent,lake.con,changed)
            with self.assertRaises(ValueError):lifecycle_addendum(self.settings,parent|{'fingerprint':'different'},lake.con)

    def test_saved_bridge_raw_recovers_without_request_and_uses_same_month_budget(self):
        references=[];parents=[]
        for month in (5,6):
            _,path=self.fixture.plan(month);run=self.fixture.execute(path)
            parent,pool=load_month_plan(self.settings,run['price_plan_path']);parents.append(parent)
            pub=publish_month_candidate(self.settings,*build_month_candidate(self.settings,parent,pool))
            references.append(core_reference(self.settings,parent,pub['publication_id']))
        parent=parents[0]
        plan=make_bridge_plan(self.settings,parent,references,self.fixture.caches['calendar'],
            start='20230504',end='20230630',target_period='2023-06')
        with Lake(month_settings(self.settings,parent)) as lake:before=TaskStore(lake,parent['campaign'],100).used()
        provider=fixtures.MonthProvider()
        def crash(*args):raise SystemExit('synthetic_after_raw')
        with self.assertRaises(SystemExit):BridgeSession(self.settings,parent,plan,max_new_calls=1,authorize_new_requests=True,
            provider_factory=lambda:provider,on_saved=crash).run()
        self.assertEqual(len(provider.calls),1)
        replay=BridgeSession(self.settings,parent,plan,max_new_calls=0,provider_factory=lambda:self.fail('must not authenticate')).run()
        self.assertTrue(replay['pass']);self.assertEqual(replay['new_business_calls'],0)
        self.assertEqual(replay['used_business_calls'],before+1)


if __name__=='__main__':unittest.main()
