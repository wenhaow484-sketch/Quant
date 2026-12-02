"""长期采集权限、官方域名、可选运行控制及80%配额；全部离线合成。"""
import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from types import SimpleNamespace
import unittest
from urllib.request import Request

import duckdb
import pandas as pd

import test_bulk_capacity as fixtures
from quant_core.bulk_capacity_runner import CapacitySession
from quant_core.bulk_tasks import task_spec
from quant_core.collection_budget import (CollectionBudget,add_collection_arguments,checked_call_limit,
    calls_remaining,call_limit_reached)
from quant_core.provider import PandaDataProvider,ProviderError,_BoundRequest
from quant_core.request_control import MarketModulePolicy,RequestPolicy,RequestController,RequestControlError,quota_module
from quant_core.locking import exclusive_file_lock


class CollectionPolicyTests(fixtures.IsolatedCase):
    def test_minute_and_daily_have_independent_response_budgets_and_cooldowns(self):
        clock = fixtures.Clock()
        market = MarketModulePolicy(daily_budget_bytes=205, response_cap_bytes=100)
        control = RequestController(self.settings, clock=clock.time, sleep=clock.sleep, market_policy=market)
        self.assertEqual(quota_module('get_stock_min_pre'), quota_module('get_stock_min_post'))
        self.assertNotEqual(quota_module('get_stock_daily_post'), quota_module('get_stock_min_post'))
        for _ in range(2):
            rid = control.acquire(5000, 'business', 'stock_minute')
            control.finish(rid, 100)
        with self.assertRaises(RequestControlError) as blocked:
            control.acquire(1, 'business', 'stock_minute')
        self.assertEqual(blocked.exception.category, 'client_daily_limit')
        rid = control.acquire(5000, 'business', 'stock_daily')
        control.finish(rid, 30, 'rate_limit')
        with self.assertRaises(RequestControlError) as daily:
            control.acquire(1, 'business', 'stock_daily')
        self.assertEqual(daily.exception.category, 'client_cooldown')
        self.assertEqual(control.summary()['estimated_bytes_by_module'], {'stock_daily':30, 'stock_minute':200})

    def test_unfinished_reservation_and_rolling_rate_apply_only_to_their_module(self):
        clock = fixtures.Clock()
        market = MarketModulePolicy(requests_per_minute=1, daily_budget_bytes=201, response_cap_bytes=100)
        def open_controller():
            return RequestController(self.settings, clock=clock.time, sleep=clock.sleep, market_policy=market)
        control = open_controller()
        rid = control.acquire(0, 'business', 'stock_minute')
        control.finish(rid, 9, 'network_or_timeout')
        control = open_controller()
        with self.assertRaises(RequestControlError) as throttled:
            control.acquire(0, 'business', 'stock_minute')
        self.assertEqual(throttled.exception.category, 'client_rate_limit')
        daily = control.acquire(0, 'business', 'stock_daily')
        control.finish(daily, 0)
        clock.now += 61
        with self.assertRaises(RequestControlError) as blocked:
            control.acquire(0, 'business', 'stock_minute')
        self.assertEqual(blocked.exception.category, 'client_daily_limit')

    def test_old_minute_receipts_charge_once_and_unclassified_transfers_still_count(self):
        from quant_core.minute_evidence import reconcile_legacy_billing
        from quant_core.lake import json_new
        control = RequestController(self.settings)
        with control._connection() as db:
            for name, size in [('minute',1700),('daily',500),('unknown',100)]:
                db.execute("insert into network_attempts values (?,1,'2026-11-29','business',101,?,2000,true,null)",[name,size])
        for name, method, size in [('minute','get_stock_min_post',1700),('daily','get_stock_daily_post',500)]:
            file = self.settings.raw / 'stock_minute_v1' / method / '202611' / name / 'receipt.json'
            file.parent.mkdir(parents=True)
            json_new(file, dict(method=method, metrics=dict(responses=[dict(kind='business',request_id=name,
                request_body_bytes=101,response_body_bytes=size)])))
        first = reconcile_legacy_billing(self.settings,'2026-11-29',0.,1)
        again = reconcile_legacy_billing(self.settings,'2026-11-29',0.,1)
        self.assertTrue(first['calls_match'])
        self.assertEqual((first['newly_attributed'],again['newly_attributed']),(2,0))
        self.assertEqual(first['ledger']['unclassified_transfers'],1)
        self.assertEqual(first['ledger']['modules']['stock_minute']['estimated_bytes_including_unknown'],1800)
        self.assertEqual(first['ledger']['modules']['stock_daily']['estimated_bytes_including_unknown'],600)

    def test_short_controller_lock_waits_for_an_existing_transfer_to_settle(self):
        control=RequestController(self.settings)
        identifier=control.acquire(20,'business')
        started=Event()
        def finish():
            started.set()
            control.finish(identifier,30)
        lock=self.settings.state/'api_control.lock'
        with ThreadPoolExecutor(max_workers=1) as workers:
            with exclusive_file_lock(lock):
                future=workers.submit(finish)
                self.assertTrue(started.wait(2))
                with self.assertRaises(TimeoutError):
                    future.result(.1)
                with self.assertRaises(RuntimeError):
                    with exclusive_file_lock(lock):
                        self.fail('task locks should remain nonblocking by default')
            future.result(timeout=5)
        rows=control.summary()['transfers']
        self.assertEqual([(r['count'],r['response_body_bytes'],r['unfinished_reserved_bytes']) for r in rows],
                         [(1,30,0)])

    def test_default_http_is_official_and_does_not_require_a_call_allowance(self):
        provider=PandaDataProvider(self.settings)
        self.assertEqual(provider._gateway(),'http://pandadata.pandaaiquant.com')
        self.assertIsNone(provider.max_calls)
        guard=_BoundRequest(provider)
        for _ in range(1001):guard.http_request(Request('http://pandadata.pandaaiquant.com/pandaData/synthetic'))
        self.assertEqual(provider._network_calls,1001)
        self.assertEqual(PandaDataProvider(self.settings,allow_http=False)._gateway(),'https://pandadata.pandaaiquant.com')

    def test_all_transports_reject_other_hosts_ports_and_embedded_secrets(self):
        for url in ('http://other.invalid','https://other.invalid','https://pandadata.pandaaiquant.com.other.invalid',
                    'http://pandadata.pandaaiquant.com:443','https://pandadata.pandaaiquant.com:80',
                    'http://pandadata.pandaaiquant.com:8000','https://synthetic:password@pandadata.pandaaiquant.com'):
            for allow_http in (False,True):
                with self.subTest(url=url,allow_http=allow_http),self.assertRaises(ProviderError):
                    PandaDataProvider(SimpleNamespace(base_url=url),allow_http=allow_http)._gateway()

    def test_cli_defaults_do_not_require_permission_flags_and_zero_stays_cache_only(self):
        parser=argparse.ArgumentParser();add_collection_arguments(parser)
        args=parser.parse_args([])
        self.assertIsNone(args.max_new_calls);self.assertTrue(args.authorize_new_requests);self.assertTrue(args.allow_http_this_run)
        args=parser.parse_args(['--max-new-calls','0','--https-only'])
        self.assertEqual(args.max_new_calls,0);self.assertFalse(args.allow_http_this_run)
        args=parser.parse_args(['--max-new-calls','1000','--allow-http-this-run','--authorize-new-requests'])
        self.assertEqual(args.max_new_calls,1000);self.assertTrue(args.allow_http_this_run)
        self.assertIsNone(calls_remaining(None,10000));self.assertEqual(calls_remaining(1,3),0)
        self.assertFalse(call_limit_reached(None,10000));self.assertTrue(call_limit_reached(0,0))
        for invalid in (-1,True,1.5):
            with self.assertRaises(ValueError):checked_call_limit(invalid)

    def test_default_eighty_percent_account_ceiling_and_conservative_estimate(self):
        policy=RequestPolicy()
        self.assertEqual((policy.requests_per_minute,policy.daily_budget_bytes),(240,4_000_000_000))
        self.assertEqual(policy.estimated_bytes(100,2),200+8192)
        for kwargs in ({'requests_per_minute':241},{'daily_budget_bytes':4_000_000_001},
                       {'billing_multiplier':.9},{'billing_multiplier':float('nan')}):
            with self.assertRaises(ValueError):RequestPolicy(**kwargs)

    def test_estimated_daily_charge_and_unknown_reservations_survive_restart(self):
        clock=fixtures.Clock();policy=RequestPolicy(daily_budget_bytes=600,response_cap_bytes=100,
            external_reserve_bytes=100,billing_multiplier=2.,per_request_overhead_bytes=20)
        control=RequestController(self.settings,policy,clock=clock.time,sleep=clock.sleep)
        first=control.acquire(10,'authentication');control.finish(first,100)
        second=control.acquire(10,'business');control.finish(second,100)
        reopened=RequestController(self.settings,policy,clock=clock.time,sleep=clock.sleep)
        self.assertEqual(reopened.summary()['estimated_account_bytes'],480)
        with self.assertRaises(RequestControlError) as error:reopened.acquire(10,'business')
        self.assertEqual(error.exception.category,'client_daily_limit')
        clock.now+=86400
        token=reopened.acquire(10,'business');reopened.finish(token,1,'network_or_timeout')
        self.assertEqual(reopened.summary()['estimated_account_bytes'],722)
        with self.assertRaises(RequestControlError):
            # 未知流量仍按完整响应预留保守计费，不因重启释放。
            RequestController(self.settings,RequestPolicy(daily_budget_bytes=400,response_cap_bytes=100,
                external_reserve_bytes=100,billing_multiplier=2.,per_request_overhead_bytes=20),
                clock=clock.time,sleep=clock.sleep).acquire(10,'business')

    def test_global_usage_can_exceed_old_seven_thousand_without_reset(self):
        path=self.settings.state/'synthetic_global.duckdb';path.parent.mkdir(parents=True,exist_ok=True)
        with duckdb.connect(str(path)) as con:
            guard=CollectionBudget(con,history_id='synthetic',catalog='state/synthetic_global.duckdb',total=7000,max_new_calls=None)
            con.execute("INSERT INTO collection_calls SELECT 'synthetic','old','task-'||i::VARCHAR,1,'synthetic','RAW_SAVED',NULL FROM range(7000) t(i)")
            guard.reserve('new','one',1);self.assertEqual(guard.used(),7001)
        with duckdb.connect(str(path)) as con:
            guard=CollectionBudget(con,history_id='synthetic',catalog='state/synthetic_global.duckdb',total=7000,max_new_calls=None)
            guard.reserve('new','two',1);self.assertEqual(guard.used(),7002)
            self.assertEqual(con.execute('SELECT total FROM collection_budgets').fetchone()[0],7000)

    def test_session_passes_old_thirty_and_sixty_four_limits_and_replay_is_zero(self):
        class Provider:
            meta={'source':'synthetic'};sensitive_values=()
            def __init__(self):self.calls=0
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def fetch(self,method,params):
                self.calls+=1;return pd.DataFrame({'symbol':['000001.SZ'],'date':['20230619']})
        class Session(CapacitySession):
            def _adopt_prior_market_s(self):pass
            def _quality(self,task,frame):return {'pass':True,'findings':[]}
            def _execute(self):
                for task in self.plan['tasks']:self._one(task['task_id'])
        tasks=[task_spec('get_trade_list',{'date':['20230619'],'exchange':'SH'},revision='synthetic-'+str(i)) for i in range(65)]
        plan={'tasks':tasks,'fingerprint':'synthetic-policy-scope'};provider=Provider()
        result=Session(self.settings,None,plan,provider_factory=lambda:provider).run()
        self.assertEqual((result['used_business_calls'],result['new_business_calls'],provider.calls),(65,65,65))
        self.assertEqual(result['budget'],30);self.assertFalse(result['budget_enforced'])
        replay=Session(self.settings,None,plan,max_new_calls=0,provider_factory=lambda:self.fail('no authentication on replay')).run()
        self.assertEqual((replay['used_business_calls'],replay['new_business_calls']),(65,0))


if __name__=='__main__':unittest.main()
