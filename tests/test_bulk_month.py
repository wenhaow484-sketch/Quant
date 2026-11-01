"""月执行、预算、故障拆批、缓存和候选发布：全合成、临时目录、无真实SDK。"""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.bulk_capacity import AdaptiveBatchPolicy, PRICE_METHODS, capacity_settings, quote_task
from quant_core.bulk_month import (MONTH_CAMPAIGN, fingerprint, load_month_plan, make_month_plan,
    month_settings, save_month_plan, task_quality, validate_month_scope)
from quant_core.bulk_month_runner import MonthSession, run_month
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import month_core_root, publish_month_candidate, query_month_candidate
from quant_core.bulk_tasks import TaskStore
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import Lake, sha256
from quant_core.provider import ProviderError


class SyntheticProvider:
    sensitive_values = ()
    meta = {'source': 'synthetic_month_provider'}

    def __init__(self, pool, mutate=None):
        self.pool, self.mutate, self.calls = pool, mutate, []
        self.last_metrics = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def fetch(self, method, params):
        self.calls.append((method, params))
        part = self.pool
        if params.get('symbol'):
            part = part.loc[part.stock_code.isin(params['symbol'])]
        frame = part[['stock_code', 'trade_date']].rename(columns={'stock_code': 'symbol', 'trade_date': 'date'}).copy()
        frame['date'] = frame.date.dt.strftime('%Y%m%d')
        if method in PRICE_METHODS:
            frame['close'] = 10.
            if method == PRICE_METHODS[0]:
                suspended = frame.symbol.eq('000002.SZ')
                frame = frame.assign(open=10., high=11., low=9., pre_close=10., volume=10000., amount=100000.,
                                     trade_status=suspended.astype(int), limit_up=11., limit_down=9.)
                frame.loc[suspended, ['volume', 'amount']] = 0.
        else:
            field = 'is_suspended' if method == 'get_suspended_list' else 'is_st'
            frame[field] = frame.symbol.eq('000002.SZ' if field == 'is_suspended' else '002411.SZ')
        self.last_metrics = {'response_body_bytes': len(frame)*50, 'request_body_bytes': 100, 'sdk_elapsed_seconds': .1}
        frame = frame.reset_index(drop=True)
        return self.mutate(method, params, frame, len(self.calls)) if self.mutate else frame


class MonthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='june-month-', dir=PROJECT_ROOT/'.tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {'QUANT_DATA_ROOT': str(self.root/'data')})
        env.start()
        self.addCleanup(env.stop)
        config = self.root/'config.toml'
        config.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()), encoding='utf-8')
        self.settings = load_settings(config)
        self.dates = pd.bdate_range('2023-06-01', '2023-06-30').difference(pd.to_datetime(['2023-06-22','2023-06-23']))
        codes = ['000001.SZ','002411.SZ','000002.SZ','302132.SZ'] + [f'{i:06d}.SZ' for i in range(3,11)]
        self.pool = pd.DataFrame([(s,d,s != '000002.SZ',s == '000002.SZ',s == '302132.SZ')
            for s in codes for d in self.dates], columns=['stock_code','trade_date','in_trade_list','in_suspended_list','identity_warning'])
        self.pool['entry_candidate'] = ~self.pool.identity_warning & self.pool.in_trade_list
        self.source = {'publication_id':'synthetic','core_manifest':'synthetic.json','core_sha256':'synthetic',
                       'expected_rule':'historical_union_security_days_v1'}
        cached_codes = codes[:2]
        remaining = sorted(set(codes)-set(cached_codes))
        self.refs = []
        provider = SyntheticProvider(self.pool)
        with Lake(capacity_settings(self.settings)) as lake:
            for method in (*PRICE_METHODS, 'get_suspended_list','get_st_list'):
                params = (quote_task(method,cached_codes,self.source)['params'] if method in PRICE_METHODS else
                          {'start_date':'20230601','end_date':'20230630'})
                frame = provider.fetch(method, params)
                if method not in PRICE_METHODS:
                    extra = frame.iloc[:20].copy()
                    extra['symbol'] = '600999.SH'
                    frame = pd.concat([frame,extra],ignore_index=True)
                record = lake.save_raw(method,params,frame,provider.meta)
                self.refs.append({'method':method,'params':params,'record':record,'source_catalog':'state/bulk_capacity_202306_v1.duckdb'})
        evidence = self.settings.reports/'synthetic_capacity.json'
        evidence.write_text('{}', encoding='utf-8')
        core_manifest = self.settings.warehouse/'synthetic.json'
        core_manifest.write_text('{}', encoding='utf-8')
        self.source['core_sha256'] = sha256(core_manifest)
        natural = pd.date_range('2023-06-01','2023-06-30')
        self.calendar_frame = pd.DataFrame({'nature_date':natural.strftime('%Y%m%d'), 'is_trade':natural.isin(self.dates).astype(int)})
        self.calendar_meta = {'method':'get_trade_cal','params':{'exchange':'SH','start_date':'20230601','end_date':'20230630'},
            'evidence_id':'synthetic-calendar','evidence_hash':'synthetic-hash','fetched_at':'2026-10-28T00:00:00+00:00'}
        optimized = {'execution_authorized':False,'source':self.source,'state_inputs_reusable':True,'batch_size':1000,
                     'cached_price_symbols':cached_codes,'remaining_price_symbols':remaining,
                     'price_tasks':[quote_task(m,remaining,self.source) for m in PRICE_METHODS]}
        self.plan = make_month_plan(self.pool,self.source,optimized,self.refs,
            evidence={'path':evidence.relative_to(self.settings.warehouse).as_posix(),'sha256':sha256(evidence)},
            calendar=self.dates,calendar_source={'legacy_run':'synthetic','evidence':[
                {'evidence_id':'synthetic-calendar','sha256':'synthetic-hash'}]},
            unit_contract={'verified':True,'evidence':['synthetic'],'volume_shares_scale':1.,'amount_cny_scale':1.},validation_count=2)

    def run_live(self, provider=None, **kwargs):
        provider = provider or SyntheticProvider(self.pool)
        result = run_month(self.settings,self.plan,self.pool,authorize_new_requests=True,
                           max_new_calls=14,provider_factory=lambda:provider,
                           policy=AdaptiveBatchPolicy(minimum_size=1),**kwargs)
        return provider,result

    def test_plan_excludes_cache_and_separates_validation_and_failure_budget(self):
        self.assertFalse(self.plan['execution_authorized'])
        self.assertEqual(self.plan['budget'],14)
        self.assertEqual(self.plan['business_budget'],{'body':2,'validation':2,'failures_retries_or_split_extra':10})
        for method,ids in self.plan['price_roots'].items():
            tasks={t['task_id']:t for t in self.plan['tasks']}
            self.assertEqual(set(tasks[ids[0]]['params']['symbol']),set(self.plan['remaining_price_symbols']))
            self.assertFalse(set(tasks[ids[0]]['params']['symbol']) & set(self.plan['cached_price_symbols']))

    def test_standing_authorization_and_optional_run_limit_validation(self):
        provider=SyntheticProvider(self.pool)
        result=run_month(self.settings,self.plan,self.pool,max_new_calls=1,provider_factory=lambda:provider)
        self.assertEqual(result['new_business_calls'],1)  # 长期授权，无需额外开关。
        for invalid in (-1,True):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                run_month(self.settings,self.plan,self.pool,max_new_calls=invalid,authorize_new_requests=True)

    def test_zero_call_cache_replay_preserves_raw_and_has_full_status_only(self):
        before={p:sha256(p) for p in self.settings.raw.rglob('*') if p.is_file()}
        def forbidden():raise AssertionError('cache-only must never authenticate')
        result=run_month(self.settings,self.plan,self.pool,max_new_calls=0,provider_factory=forbidden)
        self.assertEqual(result['new_business_calls'],0)
        self.assertEqual(result['states']['COMPLETED'],4)
        self.assertEqual(result['stopped_reason'],'run_call_limit')
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        self.assertFalse(report['structural_pass'])
        self.assertEqual(report['missing_key_counts'],{'plain':200,'post':200,'suspension':0,'st':0})
        self.assertEqual(report['awaiting_download_key_counts'],report['missing_key_counts'])
        self.assertFalse(any(report['unexplained_missing_keys'].values()))
        self.assertEqual(len(tables['universe']),240)
        self.assertEqual(len(report['outside_candidate_keys']['get_st_list']),20)
        self.assertEqual(before,{p:sha256(p) for p in self.settings.raw.rglob('*') if p.is_file()})
        with self.assertRaises(ValueError):publish_month_candidate(self.settings,tables,report)
        self.assertFalse(month_core_root(self.settings).exists())

    def test_universe_status_values_keep_their_actual_raw_provenance(self):
        self.pool['is_st']=pd.NA
        self.pool['is_suspended']=pd.NA
        self.pool['st_evidence_id']='old-ST'
        self.pool['suspension_evidence_id']='old-S'
        self.pool['st_observed_at']='2023-06-01T00:00:00+00:00'
        self.pool['suspension_observed_at']='2023-06-01T00:00:00+00:00'
        run_month(self.settings,self.plan,self.pool,max_new_calls=0)
        tables,_=build_month_candidate(self.settings,self.plan,self.pool)
        universe=tables['universe']
        st=next(r['record']['batch_id'] for r in self.plan['reuse'] if r['method']=='get_st_list')
        suspended=next(r['record']['batch_id'] for r in self.plan['reuse'] if r['method']=='get_suspended_list')
        self.assertTrue(universe.st_evidence_id.eq(st).all())
        self.assertTrue(universe.suspension_evidence_id.eq(suspended).all())
        self.assertTrue(universe.source_st_evidence_id.eq('old-ST').all())
        self.assertTrue(universe.source_is_st.isna().all())

    def test_completed_month_reuses_cache_publishes_and_keeps_windows_missing(self):
        provider,result=self.run_live()
        self.assertIsNone(result['stopped_reason'])
        self.assertEqual(len(provider.calls),4)
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        self.assertTrue(report['structural_pass'])
        self.assertEqual(report['known_later_delisted_coverage'][0]['actual_plain_security_days'],20)
        self.assertEqual(report['identity_warning_rows'],20)
        self.assertEqual(set(tables['daily_prices'].raw_batch_id),{p['batch_id'] for p in report['inputs'] if p['method']=='get_stock_daily'})
        self.assertTrue(tables['window_status'].mom_20.isna().all())
        self.assertTrue(tables['window_status'].label_20.isna().all())
        self.assertFalse(tables['universe'].research_ready.any())
        first=publish_month_candidate(self.settings,tables,report)
        second=publish_month_candidate(self.settings,tables,report)
        self.assertEqual(first['publication_id'],second['publication_id'])
        self.assertEqual(second['snapshot']['created_partitions'],0)
        self.assertFalse(second['new_publication'])
        self.assertFalse(self.settings.catalog.exists())
        frame=query_month_candidate(self.settings,'SELECT count(*) n FROM june_core.daily_prices JOIN june_core.adjusted_close USING(stock_code,trade_date)')
        self.assertEqual(frame.iloc[0].n,240)
        resume=run_month(self.settings,self.plan,self.pool,max_new_calls=0,provider_factory=lambda:None)
        self.assertIsNone(resume['stopped_reason'])
        self.assertEqual(resume['used_business_calls'],4)

    def test_crash_after_saved_raw_recovers_without_duplicate_request(self):
        def stop(*_):raise KeyboardInterrupt('synthetic saved Raw crash')
        provider=SyntheticProvider(self.pool)
        with self.assertRaises(KeyboardInterrupt):self.run_live(provider,on_saved=stop)
        next_provider,result=self.run_live()
        self.assertEqual(len(next_provider.calls),3)
        self.assertEqual(result['used_business_calls'],4)
        self.assertIsNone(result['stopped_reason'])

    def test_truncated_parent_splits_and_restarts_from_persisted_children(self):
        def truncate(method,params,frame,number):
            return frame.iloc[:-1] if method==PRICE_METHODS[0] and number==1 else frame
        provider=SyntheticProvider(self.pool,truncate)
        result=self.run_live(provider)[1]
        self.assertIsNone(result['stopped_reason'])
        self.assertTrue(result['edges'])
        self.assertEqual([len(c[1]['symbol']) for c in provider.calls[:3]],[10,5,5])
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        self.assertTrue(report['structural_pass'])
        self.assertEqual(len(tables['daily_prices']),240)
        self.assertIn(False,[q['pass'] for k,q in report['independent_checks'].items() if k.startswith('failed_parent:')])
        resumed=run_month(self.settings,self.plan,self.pool,max_new_calls=0)
        self.assertIsNone(resumed['stopped_reason'])
        self.assertEqual(resumed['used_business_calls'],result['used_business_calls'])

    def test_interrupted_first_child_keeps_lineage_and_does_not_retry_parent(self):
        def fail(method,params,frame,number):
            if number==1:return frame.iloc[:-1]
            return frame
        provider=SyntheticProvider(self.pool,fail)
        saved=[]
        def stop(task,record):
            saved.append(task)
            if len(saved)==2:raise KeyboardInterrupt('synthetic child interruption')
        with self.assertRaises(KeyboardInterrupt):self.run_live(provider,on_saved=stop)
        next_provider,result=self.run_live()
        self.assertIsNone(result['stopped_reason'])
        self.assertNotIn(10,[len(p['symbol']) for m,p in next_provider.calls if m==PRICE_METHODS[0]])
        self.assertTrue(build_month_candidate(self.settings,self.plan,self.pool)[1]['structural_pass'])

    def test_abnormal_price_stops_without_capacity_split(self):
        def mutate(method,params,frame,number):
            if number==1:frame.loc[0,'close']=-1.
            return frame
        provider,result=self.run_live(SyntheticProvider(self.pool,mutate))
        self.assertEqual(len(provider.calls),1)
        self.assertFalse(result['edges'])
        self.assertFalse(build_month_candidate(self.settings,self.plan,self.pool)[1]['structural_pass'])

    def test_quantity_error_is_not_a_capacity_error(self):
        def mutate(method,params,frame,number):
            if number==1:frame.loc[0,'amount']=1e10
            return frame
        provider,result=self.run_live(SyntheticProvider(self.pool,mutate))
        self.assertEqual(len(provider.calls),1)
        self.assertFalse(result['edges'])
        self.assertIn('data_quality',result['stopped_reason'])

    def test_status_conflict_stops_ordinary_batch_immediately(self):
        def mutate(method,params,frame,number):
            if number==1:frame.loc[0,'trade_status']=1-int(frame.loc[0,'trade_status'])
            return frame
        provider,result=self.run_live(SyntheticProvider(self.pool,mutate))
        self.assertEqual(len(provider.calls),1)
        self.assertFalse(result['edges'])
        self.assertIn('data_quality',result['stopped_reason'])

    def test_normalized_duplicate_keys_cannot_mark_complete(self):
        task=next(t for t in self.plan['tasks'] if self.plan['roles'][t['task_id']]=='price')
        frame=SyntheticProvider(self.pool).fetch(task['method'],task['params'])
        duplicate=frame.iloc[:1].copy()
        duplicate['date']=pd.to_datetime(duplicate.date).dt.strftime('%Y-%m-%d')
        quality=task_quality(task,self.pool,pd.concat([frame,duplicate],ignore_index=True))
        self.assertFalse(quality['pass'])

    def test_independent_price_difference_blocks_publication(self):
        def mutate(method,params,frame,number):
            if number==3:frame.loc[0,'close']=10.1
            return frame
        _,result=self.run_live(SyntheticProvider(self.pool,mutate))
        self.assertEqual(result['stopped_reason'],'independent_values_differ')
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        self.assertFalse(report['structural_pass'])
        with self.assertRaises(ValueError):publish_month_candidate(self.settings,tables,report)

    def test_rate_limit_and_budget_survive_restart_without_extra_authentication(self):
        def fail(*_):raise ProviderError('rate_limit')
        _,first=self.run_live(SyntheticProvider(self.pool,fail))
        self.assertEqual(first['used_business_calls'],1)
        self.assertEqual(first['stopped_reason'],'rate_limit')
        def forbidden():raise AssertionError('must respect retry window')
        again=run_month(self.settings,self.plan,self.pool,max_new_calls=14,authorize_new_requests=True,provider_factory=forbidden)
        self.assertEqual(again['used_business_calls'],1)
        self.assertEqual(again['stopped_reason'],'retry_window')

    def test_daily_limit_defers_restart_and_keeps_spent_business_budget(self):
        def fail(*_):raise ProviderError('client_daily_limit')
        _,result=self.run_live(SyntheticProvider(self.pool,fail))
        self.assertEqual(result['stopped_reason'],'client_daily_limit')
        with duckdb.connect(str(month_settings(self.settings).catalog),read_only=True) as con:
            retry=con.execute("SELECT retry_at FROM download_tasks WHERE category='client_daily_limit'").fetchone()[0]
            self.assertTrue(retry.endswith('+00:00'))
        def forbidden():raise AssertionError('daily limit must not authenticate again')
        again=run_month(self.settings,self.plan,self.pool,max_new_calls=14,authorize_new_requests=True,provider_factory=forbidden)
        self.assertEqual(again['used_business_calls'],1)
        self.assertEqual(again['stopped_reason'],'retry_window')

    def test_repeated_unknown_outcome_cannot_trigger_a_third_request(self):
        def interrupted(*_):raise KeyboardInterrupt('synthetic network outcome unknown')
        for _ in range(2):
            with self.assertRaises(KeyboardInterrupt):self.run_live(SyntheticProvider(self.pool,interrupted))
        def forbidden():raise AssertionError('attempt limit must stop before authentication')
        result=run_month(self.settings,self.plan,self.pool,max_new_calls=14,authorize_new_requests=True,provider_factory=forbidden)
        self.assertEqual(result['used_business_calls'],2)
        self.assertIn('task_attempt_limit',result['stopped_reason'])

    def test_true_only_state_cache_cannot_fill_unseen_symbols_with_false(self):
        ref=next(r for r in self.plan['reuse'] if r['method']=='get_suspended_list')
        frame=SyntheticProvider(self.pool).fetch(ref['method'],ref['params'])
        frame=frame.loc[frame.is_suspended.eq(True)]
        with Lake(capacity_settings(self.settings)) as lake:
            ref['record']=lake.save_raw(ref['method'],ref['params'],frame,{'source':'synthetic_incomplete_cache'})
        result=run_month(self.settings,self.plan,self.pool,max_new_calls=0)
        self.assertEqual(result['new_business_calls'],0)
        self.assertEqual(result['stopped_reason'],'cached_quality_changed')
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        self.assertGreater(report['missing_key_counts']['suspension'],0)
        self.assertTrue(tables['status_daily'].is_suspended.isna().any())
        self.assertFalse(report['structural_pass'])

    def test_1000_500_250_fallback_keeps_evidence_and_stays_within_fourteen(self):
        extra=[f'{300001+i:06d}.SZ' for i in range(990)]
        rows=pd.DataFrame([(s,d,True,False,False,True) for s in extra for d in self.dates],columns=self.pool.columns)
        pool=pd.concat([self.pool,rows],ignore_index=True)
        provider=SyntheticProvider(pool)
        refs=[]
        with Lake(capacity_settings(self.settings)) as lake:
            for ref in self.refs:
                record=lake.save_raw(ref['method'],ref['params'],provider.fetch(ref['method'],ref['params']),provider.meta)
                refs.append(ref|{'record':record})
        cached=self.plan['cached_price_symbols']
        remaining=sorted(set(pool.stock_code)-set(cached))
        optimized={'execution_authorized':False,'source':self.source,'state_inputs_reusable':True,'batch_size':1000,
            'cached_price_symbols':cached,'remaining_price_symbols':remaining,
            'price_tasks':[quote_task(m,remaining,self.source) for m in PRICE_METHODS]}
        plan=make_month_plan(pool,self.source,optimized,refs,evidence=self.plan['capacity_evidence'],
            calendar=self.dates,calendar_source=self.plan['calendar_source'],unit_contract=self.plan['unit_contract'],validation_count=2)
        def limit(method,params,frame,number):
            if len(params['symbol'])>250:raise ProviderError('response_size_limit')
            return frame
        provider=SyntheticProvider(pool,limit)
        result=run_month(self.settings,plan,pool,max_new_calls=14,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertIsNone(result['stopped_reason'])
        sizes=[len(params['symbol']) for _,params in provider.calls]
        self.assertEqual(sizes[:4],[1000,500,250,250])
        self.assertEqual(result['used_business_calls'],12)
        self.assertTrue(result['edges'])
        tables,report=build_month_candidate(self.settings,plan,pool)
        self.assertTrue(report['structural_pass'])
        self.assertEqual(len(tables['daily_prices']),20040)

    def test_campaign_history_is_preserved_without_enforcing_old_budget(self):
        run_month(self.settings,self.plan,self.pool,max_new_calls=0)
        with Lake(month_settings(self.settings)) as lake:
            store=TaskStore(lake,campaign=MONTH_CAMPAIGN,budget=14)
            for i in range(7):
                for identifier in self.plan['price_roots'][PRICE_METHODS[0]]+self.plan['price_roots'][PRICE_METHODS[1]]:
                    lake.con.execute("INSERT INTO api_attempts VALUES (?,?,?,NULL,NULL,NULL,'INTERRUPTED','synthetic',NULL)",[MONTH_CAMPAIGN,identifier,100+i])
        provider=SyntheticProvider(self.pool)
        result=run_month(self.settings,self.plan,self.pool,provider_factory=lambda:provider)
        self.assertEqual(result['used_business_calls'],18)
        self.assertEqual(result['new_business_calls'],4)
        self.assertIsNone(result['stopped_reason']);self.assertFalse(result['budget_enforced'])

    def test_extra_splits_resume_past_old_budget_and_still_require_independent_checks(self):
        remaining=self.plan['remaining_price_symbols']
        optimized={'execution_authorized':False,'source':self.source,'state_inputs_reusable':True,'batch_size':1000,
            'cached_price_symbols':self.plan['cached_price_symbols'],'remaining_price_symbols':remaining,
            'price_tasks':[quote_task(m,remaining[i:i+2],self.source) for m in PRICE_METHODS for i in range(0,len(remaining),2)]}
        plan=make_month_plan(self.pool,self.source,optimized,self.refs,evidence=self.plan['capacity_evidence'],
            calendar=self.dates,calendar_source=self.plan['calendar_source'],unit_contract=self.plan['unit_contract'],validation_count=2)
        def truncated_once(method,params,frame,number):
            return frame.iloc[:-1] if number==1 else frame
        provider=SyntheticProvider(self.pool,truncated_once)
        result=run_month(self.settings,plan,self.pool,max_new_calls=14,authorize_new_requests=True,
            provider_factory=lambda:provider,policy=AdaptiveBatchPolicy(minimum_size=1))
        self.assertEqual(result['stopped_reason'],'run_call_limit')
        self.assertEqual(result['used_business_calls'],14)
        self.assertEqual(len(provider.calls),14)
        self.assertFalse(build_month_candidate(self.settings,plan,self.pool)[1]['structural_pass'])
        again=run_month(self.settings,plan,self.pool,provider_factory=lambda:provider,policy=AdaptiveBatchPolicy(minimum_size=1))
        self.assertGreater(again['used_business_calls'],14);self.assertIsNone(again['stopped_reason'])
        self.assertTrue(build_month_candidate(self.settings,plan,self.pool)[1]['structural_pass'])

    def test_changed_plan_or_corrupt_cache_never_auto_redownloads(self):
        run_month(self.settings,self.plan,self.pool,max_new_calls=0)
        changed=self.plan | {'fingerprint':'changed'}
        with self.assertRaises(ValueError):run_month(self.settings,changed,self.pool,max_new_calls=0)
        target=self.settings.warehouse/self.refs[0]['record']['manifest_path']
        target.write_text('{}',encoding='utf-8')
        with self.assertRaises(ValueError):run_month(self.settings,self.plan,self.pool,max_new_calls=0)

    def test_plain_cache_cannot_impersonate_adjusted_close(self):
        plain=next(r for r in self.plan['reuse'] if r['method']==PRICE_METHODS[0])
        post=next(r for r in self.plan['reuse'] if r['method']==PRICE_METHODS[1])
        post['record']=plain['record']
        with self.assertRaises(ValueError):run_month(self.settings,self.plan,self.pool,max_new_calls=0)

    def test_scope_rejects_market_month_extra_symbols_fields_or_months(self):
        task=next(t for t in self.plan['tasks'] if self.plan['roles'][t['task_id']]=='price')
        for params in (task['params']|{'symbol':None},task['params']|{'symbol':['999999.SH']},
                       task['params']|{'start_date':'20230501'},task['params']|{'fields':['volume']}):
            with self.subTest(params=params),self.assertRaises(ProviderError):
                validate_month_scope(task['method'],params,set(self.pool.stock_code))

    def test_manifest_and_views_switch_atomically_and_old_version_remains_queryable(self):
        self.run_live()
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        first=publish_month_candidate(self.settings,tables,report)
        changed={k:f.copy() for k,f in tables.items()}
        changed['daily_prices'].loc[0,'close']=10.1
        def stop():raise KeyboardInterrupt('synthetic transaction interruption')
        with self.assertRaises(KeyboardInterrupt):publish_month_candidate(self.settings,changed,report,before_commit=stop)
        self.assertEqual(query_month_candidate(self.settings,'SELECT sum(close) n FROM june_core.daily_prices').iloc[0].n,2400.)
        second=publish_month_candidate(self.settings,changed,report)
        self.assertNotEqual(first['publication_id'],second['publication_id'])
        self.assertEqual(query_month_candidate(self.settings,'SELECT sum(close) n FROM june_core.daily_prices',first['publication_id']).iloc[0].n,2400.)

    def test_failed_manifest_is_retryable_and_bad_parquet_or_sql_is_rejected(self):
        self.run_live()
        tables,report=build_month_candidate(self.settings,self.plan,self.pool)
        def interrupted(value,handle,**_):
            handle.write('{')
            raise KeyboardInterrupt('synthetic JSON interruption')
        with patch('quant_core.lake.json.dump',side_effect=interrupted),self.assertRaises(KeyboardInterrupt):
            publish_month_candidate(self.settings,tables,report)
        result=publish_month_candidate(self.settings,tables,report)
        with self.assertRaises(ValueError):query_month_candidate(self.settings,'DELETE FROM june_core.daily_prices')
        manifest=Path(result['snapshot']['manifest'])
        content=json.loads(manifest.read_text(encoding='utf-8'))
        parquet=month_core_root(self.settings)/content['files'][0]['path']
        parquet.write_bytes(b'synthetic corruption')
        with self.assertRaises(ValueError):query_month_candidate(self.settings,'SELECT 1')

    def test_saved_plan_fingerprint_and_cache_are_revalidated(self):
        path=save_month_plan(self.settings,self.plan)
        with patch('quant_core.bulk_month.query_bulk_pilot',return_value=self.pool), patch(
                'quant_core.bulk_month.read_cached_inputs',return_value=[(self.calendar_frame,self.calendar_meta)]):
            loaded,pool=load_month_plan(self.settings,path)
        self.assertEqual(loaded,self.plan)
        content=json.loads(path.read_text(encoding='utf-8'))
        content['budget']=15
        path.write_text(json.dumps(content),encoding='utf-8')
        with self.assertRaises(ValueError):load_month_plan(self.settings,path)


if __name__=='__main__':
    unittest.main()
