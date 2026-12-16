"""容量、预算、节流和流量的离线故障测试；无真实SDK或网络。"""
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

import duckdb
import pandas as pd

from quant_core.bulk_capacity import (AdaptiveBatchPolicy, CAPACITY_CAMPAIGN, PLAIN_FIELDS, capacity_plan,
    capacity_settings, representative_symbols, validate_capacity_scope)
from quant_core.bulk_capacity_runner import CapacitySession, compare_frames
from quant_core.legacy_campaigns.bulk_capacity_report import forecast_capacity
from quant_core.bulk_tasks import PILOT_SYMBOLS, TaskStore, bulk_settings, monthly_quote_tasks, task_spec
from quant_core.bulk_runner import run_pilot_tasks
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import Lake
from quant_core.provider import PandaDataProvider, ProviderError, _MeasuredOpener, _category
from quant_core.request_control import RequestController, RequestControlError, RequestPolicy


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='capacity-',dir=PROJECT_ROOT/'.tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ,{'QUANT_DATA_ROOT':str(self.root/'data')})
        env.start();self.addCleanup(env.stop)
        path = self.root/'config.toml'
        path.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()),encoding='utf-8')
        self.settings = load_settings(path)


class Clock:
    def __init__(self):self.now=1_750_000_000.;self.waited=0.
    def time(self):return self.now
    def sleep(self,value):self.now+=value;self.waited+=value


class RequestControlTests(IsolatedCase):
    def controller(self,**kwargs):
        clock=getattr(self,'clock',None) or Clock();self.clock=clock
        return RequestController(self.settings,RequestPolicy(**({'external_reserve_bytes':0,'billing_multiplier':1.,'per_request_overhead_bytes':0}|kwargs)),clock=clock.time,sleep=clock.sleep)

    def test_config_cannot_reach_account_ceiling_or_disable_safety_margin(self):
        for kwargs in ({'requests_per_minute':300},{'daily_budget_bytes':5_000_000_000},{'response_cap_bytes':70_000_000}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):RequestPolicy(**kwargs)

    def test_minute_and_spacing_limits_persist_across_reopen(self):
        first=self.controller(requests_per_minute=2,response_cap_bytes=128)
        first.acquire(10,'business')
        second=self.controller(requests_per_minute=2,response_cap_bytes=128)
        second.acquire(10,'authentication')
        self.assertEqual(self.clock.waited,30.)
        with self.assertRaises(RequestControlError) as error:second.acquire(10,'business')
        self.assertEqual(error.exception.category,'client_rate_limit')
        self.clock.now+=31
        second.acquire(10,'business')

    def test_daily_reservation_and_unknown_interruption_do_not_reset(self):
        first=self.controller(daily_budget_bytes=900,response_cap_bytes=400)
        token=first.acquire(20,'business')
        first.finish(token,7,'network_or_timeout')
        again=self.controller(daily_budget_bytes=900,response_cap_bytes=400)
        again.acquire(20,'business')
        with self.assertRaises(RequestControlError) as error:again.acquire(20,'business')
        self.assertEqual(error.exception.category,'client_daily_limit')
        self.assertEqual(sum(r['unfinished_reserved_bytes'] for r in again.summary()['transfers']),802)
        self.clock.now+=86400
        again.acquire(20,'business')

    def test_success_releases_only_unused_response_reservation(self):
        control=self.controller(daily_budget_bytes=900,response_cap_bytes=400)
        token=control.acquire(20,'business');control.finish(token,10)
        self.assertEqual(control.summary()['transfers'][0]['unfinished_reserved_bytes'],0)
        self.assertEqual(control.summary()['transfers'][0]['response_body_bytes'],10)
        control.acquire(20,'business')

    def test_429_cooldown_survives_another_controller(self):
        control=self.controller(response_cap_bytes=128)
        token=control.acquire(10,'business');control.finish(token,20,'rate_limit')
        second=self.controller(response_cap_bytes=128)
        with self.assertRaises(RequestControlError) as error:second.acquire(10,'business')
        self.assertEqual(error.exception.category,'client_cooldown')

    def test_measured_opener_counts_body_bytes_without_recording_payload_or_headers(self):
        provider=PandaDataProvider(self.settings);provider._active_method='get_stock_daily'
        provider._control=self.controller(response_cap_bytes=128)
        raw=io.BytesIO(b'123456789')
        raw.headers={'Content-Type':'application/json; charset=utf-8','Content-Encoding':''}
        opener=_MeasuredOpener(SimpleNamespace(open=lambda *a,**k:raw),provider)
        response=opener.open(Request('https://example.invalid',data=b'synthetic-secret'))
        self.assertEqual(response.read(),b'123456789')
        provider._finish_transfers()
        metric=provider.transfer_metrics()[0]
        self.assertEqual(metric['response_body_bytes'],9)
        self.assertEqual(metric['request_body_bytes'],16)
        self.assertNotIn('synthetic-secret',json.dumps(provider.transfer_metrics()))
        with duckdb.connect(str(provider._control.path),read_only=True) as con:
            self.assertEqual(con.execute('SELECT response_bytes,finished FROM network_attempts').fetchone(),(9,True))

    def test_response_size_cap_aborts_instead_of_returning_a_partial_frame(self):
        provider=PandaDataProvider(self.settings);provider._active_method='get_stock_daily'
        provider._control=self.controller(response_cap_bytes=5)
        raw=io.BytesIO(b'0123456789');raw.headers={}
        opener=_MeasuredOpener(SimpleNamespace(open=lambda *a,**k:raw),provider)
        response=opener.open(Request('https://example.invalid'))
        with self.assertRaises(RequestControlError):response.read()
        provider._finish_transfers(category='response_size_limit')
        self.assertEqual(provider.transfer_metrics()[0]['response_body_bytes'],6)

    def test_http_error_body_is_measured_and_error_category_remains_safe(self):
        provider=PandaDataProvider(self.settings);provider._active_method='get_stock_daily'
        provider._control=self.controller(response_cap_bytes=128)
        error=HTTPError('https://example.invalid',429,'limited',{},io.BytesIO(b'limited'))
        def fail(*args,**kwargs):raise error
        opener=_MeasuredOpener(SimpleNamespace(open=fail),provider)
        with self.assertRaises(HTTPError) as caught:opener.open(Request('https://example.invalid'))
        self.assertEqual(caught.exception.read(),b'limited')
        provider._finish_transfers(category='rate_limit')
        self.assertEqual(provider.transfer_metrics()[0]['response_body_bytes'],7)
        self.assertEqual(_category(RuntimeError('Unexpected error: request_control:client_daily_limit private')),'client_daily_limit')


def synthetic_pool():
    symbols=list(dict.fromkeys(PILOT_SYMBOLS+[f'{300001+i:06d}.SZ' for i in range(1000)]))[:1000]
    rows=[(s,d,True,False,False) for s in symbols for d in pd.to_datetime(['20230601','20230602'])]
    return pd.DataFrame(rows,columns=['stock_code','trade_date','in_trade_list','in_suspended_list','identity_warning'])


class FakeCapacityProvider:
    meta={'source':'synthetic'}
    sensitive_values=()
    def __init__(self,pool,*,truncate=False,error=None):
        self.pool,self.truncate,self.error=pool,truncate,error
        self.calls=[];self.last_metrics={}
    def __enter__(self):return self
    def __exit__(self,*args):return False
    def fetch(self,method,params):
        self.calls.append((method,params))
        if self.error:raise ProviderError(self.error)
        selected=self.pool
        if params.get('symbol'):selected=selected.loc[selected.stock_code.isin(params['symbol'])]
        selected=selected.loc[selected.trade_date.between(pd.Timestamp(params['start_date']),pd.Timestamp(params['end_date']))]
        frame=selected[['stock_code','trade_date']].rename(columns={'stock_code':'symbol','trade_date':'date'}).copy()
        frame['date']=frame.date.dt.strftime('%Y%m%d')
        if method.startswith('get_stock_daily'):
            frame['close']=10.
            if method=='get_stock_daily':
                frame=frame.assign(open=10.,high=11.,low=9.,pre_close=10.,volume=10000.,amount=100000.,trade_status=0,limit_up=11.,limit_down=9.)
        else:
            field='is_suspended' if method=='get_suspended_list' else 'is_st'
            frame[field]=frame.symbol.eq('002411.SZ')
            if params.get(field) is not None:frame=frame.loc[frame[field].eq(params[field])]
        if self.truncate and len(params.get('symbol',[]))==100 and method=='get_stock_daily':frame=frame.iloc[:-1]
        self.last_metrics={'response_body_bytes':len(frame)*50,'request_body_bytes':100,'sdk_elapsed_seconds':.1,'http_calls':1}
        return frame.reset_index(drop=True)


class CapacityTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.pool=synthetic_pool()
        self.source={'core_sha256':'synthetic','publication_id':'synthetic','expected_rule':'historical_union_security_days_v1'}
        self.plan=capacity_plan(self.pool,self.source)

    def test_plan_is_compact_deterministic_nested_and_never_authorizes_market_month(self):
        self.assertEqual(self.plan,capacity_plan(self.pool,self.source))
        self.assertEqual(len(self.plan['tasks']),29)
        self.assertFalse(self.plan['full_month_price_execution_authorized'])
        self.assertEqual(self.plan['budget'],30)
        for task in self.plan['tasks']:
            self.assertLess(len(json.dumps(task['expected'])),400)
            validate_capacity_scope(task['method'],task['params'],set(self.plan['symbols']))

    def test_scope_rejects_unbounded_month_prices_or_expansion_outside_frozen_sample(self):
        for params in ({'start_date':'20230601','end_date':'20230630','fields':[],'indicator':'','st':True},
                       {'symbol':['999999.SZ'],'start_date':'20230601','end_date':'20230630','fields':[],'indicator':'','st':True}):
            with self.assertRaises(ProviderError):validate_capacity_scope('get_stock_daily',params,set(self.plan['symbols']))

    def test_sample_keeps_known_representatives_and_excludes_identity_warning(self):
        pool=self.pool.copy();blocked=pool.stock_code.iloc[-1]
        pool.loc[pool.stock_code.eq(blocked)&pool.trade_date.eq(pool.trade_date.min()),'identity_warning']=True
        with self.assertRaises(ValueError):representative_symbols(pool,count=1000)
        chosen=representative_symbols(pool,count=999)
        self.assertTrue(set(PILOT_SYMBOLS).issubset(chosen));self.assertNotIn(blocked,chosen)

    def test_partial_restart_reuses_raw_and_campaign_budget_never_restarts(self):
        fake=FakeCapacityProvider(self.pool)
        for expected in (1,2):
            result=CapacitySession(self.settings,self.pool,self.plan,max_new_calls=1,provider_factory=lambda:fake).run()
            self.assertEqual(result['used_business_calls'],expected)
            self.assertEqual(result['stopped_reason'],'run_call_limit')
        self.assertEqual(len(fake.calls),2)
        self.assertFalse(bulk_settings(self.settings).catalog.exists())
        result=CapacitySession(self.settings,self.pool,self.plan,max_new_calls=0,
            provider_factory=lambda:self.fail('must not authenticate')).run()
        self.assertEqual(result['new_business_calls'],0)

    def test_complete_synthetic_campaign_stays_below_thirty_and_compares_all_tiers(self):
        fake=FakeCapacityProvider(self.pool)
        result=CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:fake).run()
        self.assertIsNone(result['stopped_reason'])
        self.assertEqual(result['used_business_calls'],29)
        self.assertEqual(result['states'],{'COMPLETED':29})
        with Lake(capacity_settings(self.settings)) as lake:
            checks=[json.loads(row[0]) for row in lake.con.execute('SELECT detail_json FROM capacity_checks').fetchall()]
            self.assertTrue(all(c['pass'] for c in checks))
        result=CapacitySession(self.settings,self.pool,self.plan,max_new_calls=0,
            provider_factory=lambda:self.fail('complete campaign cannot authenticate again')).run()
        self.assertEqual(result['new_business_calls'],0)

    def test_failure_splits_to_smaller_batches_and_stops_further_growth(self):
        fake=FakeCapacityProvider(self.pool,truncate=True)
        result=CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:fake).run()
        self.assertEqual(result['stopped_reason'],'larger_batch_stopped_after_fallback')
        self.assertTrue(any(len(p['symbol'])==50 for _,p in fake.calls))
        self.assertFalse(any(len(p.get('symbol',[]))>100 for _,p in fake.calls))
        with Lake(capacity_settings(self.settings)) as lake:
            self.assertTrue(lake.con.execute("SELECT count(*) FROM capacity_checks WHERE check_id LIKE 'fallback:%'").fetchone()[0])

    def test_rate_limit_stops_after_one_attempt_and_is_not_blindly_retried(self):
        fake=FakeCapacityProvider(self.pool,error='rate_limit')
        result=CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:fake).run()
        self.assertEqual(result['stopped_reason'],'rate_limit');self.assertEqual(len(fake.calls),1)
        self.assertEqual(result['used_business_calls'],1)
        second=CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:self.fail('cooldown must precede authentication')).run()
        self.assertEqual(second['stopped_reason'],'retry_window')
        self.assertEqual(second['used_business_calls'],1)

    def test_expired_retry_window_can_resume_without_resetting_campaign_budget(self):
        CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:FakeCapacityProvider(self.pool,error='rate_limit')).run()
        with Lake(capacity_settings(self.settings)) as lake:
            lake.con.execute("UPDATE download_tasks SET retry_at='2000-01-01T00:00:00+00:00' WHERE status='RETRY'")
        fake=FakeCapacityProvider(self.pool)
        result=CapacitySession(self.settings,self.pool,self.plan,max_new_calls=1,provider_factory=lambda:fake).run()
        self.assertEqual(result['used_business_calls'],2)
        self.assertEqual(result['new_business_calls'],1)

    def test_daily_limit_stops_until_shanghai_next_day_without_discarding_task(self):
        result=CapacitySession(self.settings,self.pool,self.plan,provider_factory=lambda:FakeCapacityProvider(self.pool,error='client_daily_limit')).run()
        self.assertEqual(result['stopped_reason'],'client_daily_limit')
        self.assertEqual(result['states'].get('RETRY'),1)
        with Lake(capacity_settings(self.settings)) as lake:
            row=lake.con.execute("SELECT retry_at FROM download_tasks WHERE status='RETRY'").fetchone()
            self.assertTrue(row[0].endswith('+00:00'))

    def test_changed_frozen_plan_is_rejected_without_new_authentication(self):
        CapacitySession(self.settings,self.pool,self.plan,max_new_calls=0).run()
        changed=capacity_plan(self.pool,self.source|{'core_sha256':'changed'})
        with self.assertRaises(ValueError):
            CapacitySession(self.settings,self.pool,changed,provider_factory=lambda:self.fail('no authentication')).run()

    def test_saved_raw_crash_recovers_without_another_request(self):
        fake=FakeCapacityProvider(self.pool)
        def crash(*args):raise KeyboardInterrupt('synthetic')
        with self.assertRaises(KeyboardInterrupt):
            CapacitySession(self.settings,self.pool,self.plan,max_new_calls=1,provider_factory=lambda:fake,on_saved=crash).run()
        result=CapacitySession(self.settings,self.pool,self.plan,max_new_calls=0,
            provider_factory=lambda:self.fail('must reuse registered Raw')).run()
        self.assertEqual(result['used_business_calls'],1)
        self.assertEqual(result['new_business_calls'],0)

    def test_independent_comparison_detects_silent_missing_keys_and_value_changes(self):
        fake=FakeCapacityProvider(self.pool)
        task=self.plan['tasks'][0]
        frame=fake.fetch(task['method'],task['params'])
        self.assertTrue(compare_frames(frame,[frame.iloc[:100],frame.iloc[100:]],PLAIN_FIELDS)['pass'])
        self.assertFalse(compare_frames(frame.iloc[:-1],[frame],PLAIN_FIELDS)['pass'])
        changed=frame.copy();changed.loc[0,'close']=10.5
        self.assertFalse(compare_frames(changed,[frame],PLAIN_FIELDS)['pass'])

    def test_adaptive_policy_shrinks_on_latency_bytes_or_incompleteness(self):
        policy=AdaptiveBatchPolicy()
        self.assertEqual(policy.next_size(1000,20.,100),500)
        self.assertLess(policy.next_size(1000,1.,20*1024*1024),1000)
        self.assertEqual(policy.next_size(1000,1.,100,complete=False),500)
        self.assertEqual(policy.next_size(500,1.,100),500)
        self.assertEqual(policy.next_size(500,1.,100,allow_growth=True),1000)

    def test_longer_month_cannot_exceed_verified_security_day_envelope(self):
        policy=AdaptiveBatchPolicy()
        self.assertEqual(policy.size_for_sessions(20),1000)
        self.assertEqual(policy.size_for_sessions(23),869)
        self.assertEqual(policy.next_size(1000,1.,100,allow_growth=True,sessions=23),869)
        dates=pd.bdate_range('2023-03-01','2023-03-31')
        symbols=self.pool.stock_code.unique()
        pool=pd.MultiIndex.from_product([symbols,dates],names=['stock_code','trade_date']).to_frame(index=False)
        tasks=monthly_quote_tasks(pool,dates,batch_size=1000,start='2023-03-01',end='2023-03-31',
            batch_policy=policy,expected_context=self.source)
        self.assertEqual([len(t['params']['symbol']) for t in tasks],[869,131])
        self.assertTrue(all(len(t['params']['symbol'])*len(dates)<=20000 for t in tasks))
        self.assertTrue(all(not t['expected']['keys'] for t in tasks))

    def test_calendar_is_required_for_adaptive_month_planning(self):
        with self.assertRaises(ValueError):
            monthly_quote_tasks(self.pool,None,batch_size=1000,start='2023-06-01',end='2023-06-30',batch_policy=AdaptiveBatchPolicy())

    def test_compact_expectations_cannot_silently_bypass_legacy_runner_quality(self):
        task=task_spec('get_trade_list',{'date':['20230601'],'exchange':'SH'},expected_context=self.source)
        with self.assertRaises(ValueError):
            run_pilot_tasks(self.settings,[task],provider_factory=lambda:self.fail('must reject before authentication'))
        self.assertFalse(bulk_settings(self.settings).catalog.exists())

    def test_forecast_never_treats_price_cache_as_complete_status_cache(self):
        profiles=[]
        for method in ('get_stock_daily','get_stock_daily_post'):
            profiles.append({'method':method,'requested_symbols':1000,'attempts':1,'task_status':'COMPLETED',
                'params':{'symbol':self.plan['symbols'],'start_date':'20230601','end_date':'20230630'},
                'rows':2000,'response_body_bytes':1000,'request_body_bytes':100,'raw_parquet_bytes':2000,
                'sdk_and_raw_save_seconds':1.,'sdk_elapsed_seconds':.5,'manifest_bytes':100})
        report={'maximum_complete_batch_tested':1000,'observations':profiles,'market':[],'checks':{}}
        forecast,optimized=forecast_capacity(self.pool,self.plan,report,self.settings)
        self.assertFalse(optimized['state_inputs_reusable'])
        self.assertEqual(optimized['new_price_calls'],0)
        self.assertEqual(optimized['new_status_calls'],2)
        self.assertIsNone(forecast['june_without_capacity_cache']['wire_body_bytes_scaled'])


if __name__=='__main__':unittest.main()
