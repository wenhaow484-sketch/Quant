from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.config import PROJECT_ROOT,load_settings
from quant_core.bulk_tasks import TaskStore,bulk_settings,pilot_plan,runner_lock,task_spec,monthly_quote_tasks
from quant_core.bulk_provider import BulkPilotProvider,validate_pilot_scope
from quant_core.bulk_runner import run_pilot_tasks
from quant_core.bulk_quality import validate_response
from quant_core.lake import Lake
from quant_core.provider import ProviderError


def pool_task(day='20230601'):
    return task_spec('get_trade_list',{'date':[day],'exchange':'SH'},expected_dates=[day])


class FakeProvider:
    meta={'source':'synthetic'}
    sensitive_values=()
    def __init__(self,error=False):self.calls=0;self.error=error
    def __enter__(self):return self
    def __exit__(self,*_):return False
    def fetch(self,method,params):
        self.calls+=1
        if self.error:raise ProviderError('network_or_timeout')
        return pd.DataFrame({'symbol':['000001.SZ']*len(params['date']),'date':params['date']})


class BulkStageTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix='bulk-test-',dir=PROJECT_ROOT/'.tmp');self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        env=patch.dict(os.environ,{'QUANT_DATA_ROOT':str(self.root/'data')});env.start();self.addCleanup(env.stop)
        config=self.root/'config.toml';config.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()),encoding='utf-8')
        self.settings=load_settings(config)

    def test_old_thirty_call_metadata_is_preserved_and_task_retries_stay_finite(self):
        with Lake(bulk_settings(self.settings)) as lake:
            store=TaskStore(lake)
            tasks=[task_spec('get_trade_list',pool_task()['params'],revision='budget-'+str(i)) for i in range(30)]
            store.register(tasks)
            for task in tasks:store.reserve(task['task_id'])
            self.assertEqual(store.reserve(tasks[0]['task_id']),2)
            with self.assertRaises(ProviderError):store.reserve(tasks[0]['task_id'])
        with Lake(bulk_settings(self.settings)) as lake:
            store=TaskStore(lake);self.assertEqual(store.used(),31)
            with self.assertRaises(ValueError):TaskStore(lake,budget=29)
        self.assertFalse(self.settings.catalog.exists())

    def test_partial_run_resumes_and_completed_raw_is_not_downloaded_again(self):
        fake=FakeProvider();tasks=[pool_task('20230601'),pool_task('20230602')]
        first=run_pilot_tasks(self.settings,tasks,max_new_calls=1,provider_factory=lambda:fake)
        second=run_pilot_tasks(self.settings,tasks,provider_factory=lambda:fake)
        third=run_pilot_tasks(self.settings,tasks,provider_factory=lambda:(_ for _ in ()).throw(AssertionError('no authentication')))
        self.assertEqual([first['new_business_calls'],second['new_business_calls'],third['new_business_calls']],[1,1,0])
        self.assertEqual(third['states'],{'COMPLETED':2});self.assertEqual(fake.calls,2)

    def test_interruption_after_raw_save_reuses_it_without_a_second_remote_call(self):
        fake=FakeProvider();task=pool_task()
        def crash(*_):raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):run_pilot_tasks(self.settings,[task],provider_factory=lambda:fake,on_saved=crash)
        result=run_pilot_tasks(self.settings,[task],provider_factory=lambda:(_ for _ in ()).throw(AssertionError('no new call')))
        self.assertEqual(result['used_business_calls'],1);self.assertEqual(result['states'],{'COMPLETED':1})

    def test_network_failure_is_retryable_but_counted(self):
        task=pool_task();first=run_pilot_tasks(self.settings,[task],provider_factory=lambda:FakeProvider(error=True))
        self.assertEqual(first['used_business_calls'],1);self.assertEqual(first['states'],{'RETRY':1})
        with Lake(bulk_settings(self.settings)) as lake:
            lake.con.execute('UPDATE download_tasks SET retry_at=NULL')
        result=run_pilot_tasks(self.settings,[task],provider_factory=FakeProvider)
        self.assertEqual(result['states'],{'COMPLETED':1});self.assertEqual(result['used_business_calls'],2)

    def test_quality_detects_truncation_date_symbol_ohlc_conflicts_and_nan(self):
        params={'symbol':['000001.SZ'],'start_date':'20230601','end_date':'20230602'}
        row=dict(symbol='000001.SZ',date='20230601',open=10.,high=11.,low=9.,close=10.5,volume=100.,amount=1000.,pre_close=10.,trade_status=0,limit_up=11.,limit_down=9.)
        expected={'keys':[['000001.SZ','20230601'],['000001.SZ','20230602']]}
        self.assertFalse(validate_response('get_stock_daily',params,expected,pd.DataFrame([row]))['pass'])
        for changed in ({'high':1.},{'volume':float('nan')},{'date':'20230701'},{'symbol':'600000.SH'}):
            self.assertFalse(validate_response('get_stock_daily',params,{},pd.DataFrame([row|changed]))['pass'])
        self.assertFalse(validate_response('get_stock_daily',params,{},pd.DataFrame([row,row|{'close':10.8}]))['pass'])
        self.assertTrue(validate_response('get_stock_daily',params,{},pd.DataFrame([row,row]))['pass'])

    def test_real_execution_scope_cannot_expand_to_market_prices_or_other_dates(self):
        for method,params in [('get_stock_daily',{'symbol':[],'start_date':'20230601','end_date':'20230630'}),
                              ('get_trade_list',{'date':['20230101'],'exchange':'SH'}),
                              ('get_st_list',{'start_date':'20230601','end_date':'20230630'})]:
            with self.assertRaises(ProviderError):validate_pilot_scope(method,params)

    def test_quotes_wait_for_both_historical_discovery_sources(self):
        quote=task_spec('get_stock_daily_post',{'symbol':['000001.SZ'],'start_date':'20230601','end_date':'20230601',
            'fields':['symbol','date','close'],'indicator':'','st':True})
        result=run_pilot_tasks(self.settings,[quote],provider_factory=lambda:(_ for _ in ()).throw(AssertionError('not allowed to authenticate')))
        self.assertEqual(result['new_business_calls'],0);self.assertEqual(result['states'],{'PENDING':1})
        result=run_pilot_tasks(self.settings,[pool_task(),quote],provider_factory=FakeProvider)
        self.assertEqual(result['new_business_calls'],1);self.assertEqual(result['states'],{'COMPLETED':1,'PENDING':1})

    def test_second_network_failure_is_terminal_and_authentication_stops_early(self):
        tasks=[pool_task('20230601'),pool_task('20230602')]
        run_pilot_tasks(self.settings,tasks,max_new_calls=1,provider_factory=lambda:FakeProvider(error=True))
        with Lake(bulk_settings(self.settings)) as lake:
            lake.con.execute('UPDATE download_tasks SET retry_at=NULL')
        result=run_pilot_tasks(self.settings,tasks,max_new_calls=1,provider_factory=lambda:FakeProvider(error=True))
        self.assertEqual(result['states'].get('FAILED'),1)
        class Denied(FakeProvider):
            def __enter__(self):raise ProviderError('authentication')
        result=run_pilot_tasks(self.settings,tasks,provider_factory=Denied)
        self.assertEqual(result['new_business_calls'],0);self.assertEqual(result['stopped_category'],'authentication')

    def test_corrupt_completed_raw_is_not_silently_redownloaded(self):
        tasks=[pool_task()]
        run_pilot_tasks(self.settings,tasks,provider_factory=FakeProvider)
        with Lake(bulk_settings(self.settings)) as lake:
            record=lake.cached(tasks[0]['method'],tasks[0]['params']);meta=lake.load_meta(record)
            lake.path(meta['parquet_path']).write_bytes(b'synthetic corruption')
        result=run_pilot_tasks(self.settings,tasks,provider_factory=lambda:(_ for _ in ()).throw(AssertionError('no redownload')))
        self.assertEqual(result['states'],{'FAILED':1});self.assertEqual(result['used_business_calls'],1)

    def test_historical_month_plan_keeps_suspended_only_and_delisted_symbols(self):
        pool=pd.DataFrame({'stock_code':['000001.SZ','002411.SZ','600000.SH'],
                           'trade_date':pd.to_datetime(['2023-06-01']*3)})
        tasks=monthly_quote_tasks(pool,None,batch_size=2,start='2023-06-01',end='2023-06-30')
        self.assertEqual(len(tasks),2)
        self.assertEqual({s for t in tasks for s in t['params']['symbol']},set(pool.stock_code))
        self.assertEqual(sum(len(t['expected']['keys']) for t in tasks),3)

    def test_os_lock_excludes_another_runner_and_releases_after_exception(self):
        with self.assertRaisesRegex(RuntimeError,'synthetic stop'):
            with runner_lock(self.settings):
                with self.assertRaises(RuntimeError):
                    with runner_lock(self.settings):pass
                raise RuntimeError('synthetic stop')
        with runner_lock(self.settings):pass


if __name__=='__main__':unittest.main()
