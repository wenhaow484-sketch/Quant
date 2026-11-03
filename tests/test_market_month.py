"""通用历史月：合成发现、冻结分母、预算、拆批和版本隔离，无SDK调用。"""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.config import load_settings,PROJECT_ROOT
from quant_core.lake import Lake
from quant_core.bulk_month import load_month_plan,month_settings
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate,query_month_candidate
from quant_core.market_cache import catalog_references
from quant_core.market_month import (make_market_plan,save_market_plan,load_market_plan,run_market_month,
    calendar_task,validate_discovery_scope)
from quant_core.market_period import month_bounds
from quant_core.provider import ProviderError


class MonthProvider:
    meta={'sdk_version':'synthetic'}
    sensitive_values=()

    def __init__(self,mutate=None):self.calls=[];self.mutate=mutate;self.last_metrics={}
    def __enter__(self):return self
    def __exit__(self,*args):return False

    @staticmethod
    def days(start,end):
        return pd.bdate_range(start,end).difference(pd.to_datetime(['2023-05-01','2023-05-02','2023-05-03','2023-06-22','2023-06-23']))

    def fetch(self,method,params):
        self.calls.append((method,params))
        if method=='get_trade_cal':
            dates=pd.date_range(params['start_date'],params['end_date'])
            frame=pd.DataFrame({'nature_date':dates.strftime('%Y%m%d'),'is_trade':dates.isin(self.days(dates[0],dates[-1])).astype(int),'exchange':'SH'})
        else:
            dates=params.get('date')
            if dates is None:dates=self.days(params['start_date'],params['end_date'])
            else:dates=pd.to_datetime([dates] if isinstance(dates,str) else dates)
            codes=params.get('symbol',['000001.SZ','000002.SZ','002411.SZ','302132.SZ','000099.SZ'])
            rows=[]
            for code in codes:
                for day in dates:
                    inactive=(code=='000099.SZ' or (code=='002411.SZ' and day>=pd.Timestamp('2023-07-12')))
                    if method=='get_trade_list' and (code=='000002.SZ' or inactive):continue
                    if method in ('get_stock_daily','get_stock_daily_post') and inactive:continue
                    rows.append((code,day.strftime('%Y%m%d')))
            frame=pd.DataFrame(rows,columns=['symbol','date'])
            if method=='get_stock_daily_post':frame['close']=10.
            if method=='get_stock_daily':
                frame=frame.assign(open=10.,high=11.,low=9.,close=10.,pre_close=10.,volume=1000.,amount=10000.,trade_status=frame.symbol.eq('000002.SZ').astype(int),limit_up=11.,limit_down=9.)
                frame.loc[frame.symbol.eq('000002.SZ'),['volume','amount']]=0.
            if method=='get_suspended_list':frame['is_suspended']=frame.symbol.eq('000002.SZ')
            if method=='get_st_list':frame['is_st']=frame.symbol.eq('002411.SZ')
        self.last_metrics={'response_body_bytes':len(frame)*10,'sdk_elapsed_seconds':.01}
        return self.mutate(method,params,frame,len(self.calls)) if self.mutate else frame


class MarketMonthTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir=PROJECT_ROOT/'.tmp',prefix='market-month-')
        self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        env=patch.dict(os.environ,{'QUANT_DATA_ROOT':str(self.root/'data')});env.start();self.addCleanup(env.stop)
        config=self.root/'settings.toml';config.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()),encoding='utf-8')
        self.settings=load_settings(config);self.provider=MonthProvider()
        with Lake(self.settings) as lake:
            params={'start_date':'20230101','end_date':'20231231','exchange':'SH'}
            record=lake.save_raw('get_trade_cal',params,self.provider.fetch('get_trade_cal',params),self.provider.meta)
        refs=catalog_references(self.settings,['catalog.duckdb'])
        self.caches={'calendar':refs[0],'trade':[],'prices':[],'states':[]}
        self.provider.calls.clear()
        self.unit={'verified':True,'evidence':['synthetic'],'volume_shares_scale':1,'amount_cny_scale':1}

    def plan(self,month=5,budget=100,caches=None,evidence_refs=(),batch_policy=None):
        plan=make_market_plan(self.settings,2023,month,caches=caches or self.caches,budget=budget,
            unit_contract=self.unit,evidence_refs=evidence_refs,batch_policy=batch_policy)
        return plan,save_market_plan(self.settings,plan)

    def execute(self,path,max_calls=40,provider=None):
        provider=provider or self.provider
        return run_market_month(self.settings,path,max_new_calls=max_calls,authorize_new_requests=True,
                                provider_factory=lambda:provider)

    def test_may_and_july_use_real_month_days_and_validated_security_day_envelope(self):
        may,_=self.plan();july,_=self.plan(7)
        self.assertEqual((len(may['calendar']),may['batch_size']),(20,1000))
        self.assertEqual((len(july['calendar']),july['batch_size']),(21,952))
        self.assertNotEqual(may['campaign'],july['campaign'])
        self.assertEqual(month_bounds('2024-02'),('20240201','20240229'))

    def test_outside_state_key_difference_preserves_null_and_passes_complete_candidate_core(self):
        def mutate(method,params,frame,number):
            if method=='get_st_list':
                extra=frame.loc[frame.symbol.eq('000001.SZ')].copy()
                extra['symbol']='001381.SZ';extra['is_st']=False
                return pd.concat([frame,extra],ignore_index=True)
            return frame
        _,path=self.plan();result=self.execute(path,provider=MonthProvider(mutate=mutate))
        self.assertIsNone(result['prices']['stopped_reason'])
        plan,pool=load_month_plan(self.settings,result['price_plan_path'])
        tables,quality=build_month_candidate(self.settings,plan,pool)
        self.assertTrue(quality['structural_pass']);self.assertFalse(any(quality['missing_key_counts'].values()))
        self.assertNotIn('001381.SZ',set(tables['universe'].stock_code))
        from quant_core.market_month import read_json_reference
        review=read_json_reference(self.settings,plan['pool_review'])
        self.assertFalse(review['identical_state_keys'])
        self.assertEqual(review['state_key_difference']['unknown_extra_suspension_days'],len(plan['calendar']))
        publish_month_candidate(self.settings,tables,quality)
        replay=self.execute(path,max_calls=0,provider=MonthProvider(mutate=mutate))
        self.assertIsNone(replay['prices']['stopped_reason'])
        self.assertEqual(replay['prices']['new_business_calls'],0)
        self.assertEqual(replay['discovery']['new_business_calls'],0)
        self.assertEqual(replay['price_plan_path'],result['price_plan_path'])

    def test_zero_call_run_never_authenticates_and_persists_campaign(self):
        plan,path=self.plan()
        def forbidden():raise AssertionError('cache-only may not authenticate')
        result=run_market_month(self.settings,path,max_new_calls=0,provider_factory=forbidden)
        self.assertEqual(result['new_business_calls'],0)
        self.assertFalse(result['discovery']['discovery_complete'])
        self.assertEqual(result['discovery']['stopped_reason'],'run_call_limit')
        self.assertTrue(month_settings(self.settings,plan).catalog.is_file())

    def test_full_month_discovery_freezes_T_union_S_and_reuses_existing_runtime_publication(self):
        plan,path=self.plan()
        result=self.execute(path)
        self.assertIsNone(result['prices']['stopped_reason'])
        price,pool=load_month_plan(self.settings,result['price_plan_path'])
        self.assertEqual(len(pool),80)
        self.assertNotIn('000099.SZ',set(pool.stock_code))
        self.assertTrue(pool.loc[pool.stock_code.eq('000002.SZ'),'in_suspended_list'].all())
        tables,report=build_month_candidate(self.settings,price,pool)
        self.assertTrue(report['structural_pass'])
        publication=publish_month_candidate(self.settings,tables,report)
        count=query_month_candidate(self.settings,'SELECT count(*) n FROM month_core.daily_prices',plan=price)
        self.assertEqual(count.iloc[0].n,80)
        again=run_market_month(self.settings,path,max_new_calls=0)
        self.assertEqual(again['new_business_calls'],0)
        self.assertEqual(again['prices']['used_business_calls'],result['prices']['used_business_calls'])
        second=publish_month_candidate(self.settings,*build_month_candidate(self.settings,price,pool))
        self.assertEqual(publication['publication_id'],second['publication_id'])
        self.assertFalse(second['new_publication'])

    def test_discovery_and_prices_share_total_budget_across_restarts(self):
        _,path=self.plan()
        first=self.execute(path,max_calls=2)
        self.assertEqual(first['discovery']['used_business_calls'],2)
        second=self.execute(path,max_calls=40)
        self.assertEqual(second['prices']['used_business_calls'],len(self.provider.calls))
        self.assertEqual(second['prices']['budget'],100)
        changed,changed_path=self.plan(budget=101)
        with self.assertRaises(ValueError):self.execute(changed_path)

    def test_missing_annual_calendar_is_planned_and_fetched_before_day_tasks(self):
        _,path=self.plan(caches={'calendar':None,'trade':[],'prices':[]})
        result=self.execute(path)
        self.assertEqual(self.provider.calls[0][0],'get_trade_cal')
        self.assertTrue(result['discovery']['discovery_complete'])
        self.assertIsNone(result['prices']['stopped_reason'])

    def test_standing_authorization_preserves_frozen_month_scope(self):
        plan,path=self.plan()
        result=run_market_month(self.settings,path,max_new_calls=65,provider_factory=lambda:self.provider)
        self.assertGreater(result['new_business_calls'],1)
        self.assertIsNone(result['prices']['stopped_reason'])
        for method,params in [('get_stock_detail',{}),('get_trade_list',{'date':['20230703'],'exchange':'SH'}),
            ('get_suspended_list',{'start_date':'20230501','end_date':'20230531','is_suspended':True})]:
            with self.assertRaises(ProviderError):validate_discovery_scope(method,params,plan)

    def test_true_only_suspension_list_cannot_fill_unseen_states_with_false(self):
        def only_true(method,params,frame,n):
            return frame.loc[frame.is_suspended].copy() if method=='get_suspended_list' else frame
        _,path=self.plan()
        with self.assertRaises(ValueError):self.execute(path,provider=MonthProvider(only_true))
        self.assertFalse(any(method.startswith('get_stock_daily') for method,_ in self.provider.calls))

    def test_confirmed_omitted_history_blocks_price_download(self):
        from quant_core.market_month import file_reference
        proof=self.settings.reports/'synthetic_lifecycle.json';proof.parent.mkdir(parents=True,exist_ok=True)
        proof.write_text(json.dumps({'facts_used':[{'stock_code':'000099.SZ','kind':'active_interval',
            'start':'2023-05-01','end':'2023-05-31','evidence_id':'synthetic','source_url':'https://example.invalid'}]}),encoding='utf-8')
        _,path=self.plan(evidence_refs=[file_reference(self.settings,proof)])
        result=self.execute(path)
        self.assertEqual(result['stopped_reason'],'confirmed_universe_omission')
        self.assertFalse(any(method.startswith('get_stock_daily') for method,_ in self.provider.calls))

    def legacy_lifecycle_addendum_case(self,verification):
        from quant_core.market_month import immutable_report,file_reference,read_json_reference
        from quant_core.lake import sha256
        proof=immutable_report(self.settings,'synthetic_legacy_addendum',{
            'kind':'month_lifecycle_addendum_v1','campaign':'older_month','parent_price_plan_hash':'synthetic',
            'facts_used':[{'stock_code':'000099.SZ','kind':'listed','date':'2024-01-01',
                'source_url':'https://example.invalid/official','source_verified':verification,'evidence_note':'synthetic verified document'}]})
        reference=file_reference(self.settings,proof);before=sha256(proof)
        _,path=self.plan(evidence_refs=[reference]);result=self.execute(path)
        price,_=load_month_plan(self.settings,result['price_plan_path']);review=read_json_reference(self.settings,price['pool_review'])
        self.assertEqual(review['categories']['BEFORE_LISTING']['security_days'],20)
        fact=review['facts_used'][0]
        self.assertIn(reference['sha256'],fact['evidence_id']);self.assertEqual(fact['evidence_reference'],reference)
        self.assertEqual(sha256(proof),before)
        replay=run_market_month(self.settings,path,max_new_calls=0,provider_factory=lambda:self.fail('no repeated requests'))
        self.assertEqual(replay['new_business_calls'],0)

    def test_verified_legacy_lifecycle_addendum_retains_hash_provenance(self):
        self.legacy_lifecycle_addendum_case(True)

    def test_legacy_statutory_disclosure_note_is_not_coerced_to_boolean(self):
        self.legacy_lifecycle_addendum_case('issuer_disclosure_2023-054_on_statutory_information_platform; exchange_pdf_unavailable_via_browser')

    def test_unverified_legacy_fact_cannot_acquire_evidence_identity(self):
        from quant_core.market_month import immutable_report,file_reference,read_lifecycle_facts
        for verification in (False,'False','unverified',None):
            with self.subTest(verification=verification):
                proof=immutable_report(self.settings,'synthetic_unverified_addendum',{
                    'kind':'month_lifecycle_addendum_v1','facts_used':[{'stock_code':'000099.SZ','kind':'listed',
                        'date':'2024-01-01','source_url':'https://example.invalid/official',
                        'source_verified':verification,'evidence_note':'not verified'}]})
                with self.assertRaisesRegex(ValueError,'生命周期事实缺少来源证据'):
                    read_lifecycle_facts(self.settings,file_reference(self.settings,proof))
                self.assertEqual(self.provider.calls,[])

    def test_capacity_failure_splits_and_retains_parent_raw_and_budget(self):
        from quant_core.bulk_capacity import AdaptiveBatchPolicy
        failed=[]
        def truncate(method,params,frame,n):
            if method=='get_stock_daily' and len(params['symbol'])==4 and not failed:
                failed.append(True);return frame.iloc[:-1].copy()
            return frame
        _,path=self.plan(batch_policy=AdaptiveBatchPolicy(minimum_size=1))
        provider=MonthProvider(truncate)
        result=self.execute(path,provider=provider)
        self.assertIsNone(result['prices']['stopped_reason'])
        # 普通失败后持久降档，后复权根也预先拆为两个子任务。
        self.assertEqual(len(result['prices']['edges']),4)
        price,pool=load_month_plan(self.settings,result['price_plan_path'])
        self.assertTrue(build_month_candidate(self.settings,price,pool)[1]['structural_pass'])

    def test_tampered_bootstrap_is_rejected(self):
        plan,path=self.plan()
        plan['budget']=999;path.write_text(json.dumps(plan),encoding='utf-8')
        with self.assertRaises(ValueError):load_market_plan(self.settings,path)

    def test_all_price_caches_leave_only_two_independent_checks(self):
        from quant_core.market_cache import choose_month_caches
        _,path=self.plan();self.execute(path)
        caches=choose_month_caches(self.settings,'2023-05',catalogs=['catalog.duckdb','state/market_202305_v1.duckdb'])
        plan=make_market_plan(self.settings,2023,5,caches=caches,budget=100,version=2,unit_contract=self.unit)
        selected=save_market_plan(self.settings,plan)
        dry=run_market_month(self.settings,selected,max_new_calls=0)
        self.assertTrue(dry['discovery']['discovery_complete'])
        self.assertEqual(dry['new_business_calls'],0)
        prices,pool=load_month_plan(self.settings,dry['price_plan_path'])
        self.assertTrue(all(not roots for roots in prices['price_roots'].values()))
        result=self.execute(selected,max_calls=2)
        self.assertEqual(result['new_business_calls'],2)
        self.assertIsNone(result['prices']['stopped_reason'])
        self.assertTrue(build_month_candidate(self.settings,prices,pool)[1]['structural_pass'])

    def test_incomplete_calendar_stops_before_any_market_discovery(self):
        def missing_day(method,params,frame,n):
            return frame.iloc[1:].copy() if method=='get_trade_cal' else frame
        _,path=self.plan(caches={'calendar':None,'trade':[],'prices':[]})
        provider=MonthProvider(missing_day);result=self.execute(path,provider=provider)
        self.assertEqual(result['discovery']['used_business_calls'],1)
        self.assertEqual(result['discovery']['stopped_reason'],'calendar_quality_failed')
        self.assertEqual([m for m,p in provider.calls],['get_trade_cal'])

    def test_cached_calendar_tampering_fails_before_authentication(self):
        _,path=self.plan()
        record=self.caches['calendar']['record'];file=self.settings.warehouse/record['manifest_path']
        file.write_text('{}',encoding='utf-8')
        def forbidden():raise AssertionError('corrupt cache cannot trigger authentication')
        with self.assertRaises(ValueError):run_market_month(self.settings,path,max_new_calls=10,authorize_new_requests=True,provider_factory=forbidden)

    def test_different_year_and_leap_month_execute_without_june_constants(self):
        plan=make_market_plan(self.settings,2024,2,caches={'calendar':None,'trade':[],'prices':[]},budget=100,unit_contract=self.unit)
        result=self.execute(save_market_plan(self.settings,plan))
        prices,pool=load_month_plan(self.settings,result['price_plan_path'])
        self.assertEqual(prices['period'],'2024-02')
        self.assertTrue(pool.trade_date.dt.year.eq(2024).all())
        self.assertEqual(prices['calendar'][-1],'20240229')

    def test_new_plan_reads_configured_batch_policy_but_explicit_policy_can_override(self):
        with self.settings.config_path.open('a',encoding='utf-8') as handle:
            handle.write('\n[bulk_download]\ninitial_size=500\n')
        plan,_=self.plan()
        self.assertEqual(plan['batch_size'],500)
        from quant_core.bulk_capacity import AdaptiveBatchPolicy
        override,_=self.plan(batch_policy=AdaptiveBatchPolicy())
        self.assertEqual(override['batch_size'],1000)


if __name__=='__main__':unittest.main()
