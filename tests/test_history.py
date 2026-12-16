"""多年度调度的全局额度、版本依赖、只补缺键及中断恢复；全合成/禁止联网。"""
import copy
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

import test_market_month as fixtures
from quant_core.bulk_tasks import TaskStore,task_spec
from quant_core.bulk_month import month_settings,load_month_plan
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate
from quant_core.collection_budget import CollectionBudget,preflight
from quant_core.cross_storage import core_reference
from quant_core.history_plan import make_history_plan,validate_history_plan
from quant_core.history_plan import month_dependencies
from quant_core.history_runner import run_history,open_history,validate_pool,HistoryBlocked,resume_history
from quant_core.history_bridge import make_union_bridge,UnionBridgeSession
from quant_core.cross_bridge import require_bridge
from quant_core.lake import Lake
from quant_core.market_cache import catalog_references,combined_calendar
from quant_core.market_month import immutable_report,file_reference
from quant_core.provider import ProviderError
from quant_core.labels_v2_storage import publish_labels_v2,query_labels_v2
import test_labels_v2 as labels_fixtures


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MarketMonthTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.s=self.f.settings

    def seed_plan(self,**kwargs):
        seeds={'months':{},'calendars':{'2023':self.f.caches['calendar']},'unit_contract':self.f.unit,'source_catalogs':['catalog.duckdb']}
        return make_history_plan(self.s,seeds,**kwargs)

    def published(self,month):
        _,path=self.f.plan(month);result=self.f.execute(path)
        plan,pool=load_month_plan(self.s,result['price_plan_path']);tables,quality=build_month_candidate(self.s,plan,pool)
        publication=publish_month_candidate(self.s,tables,quality)
        return {'core_reference':core_reference(self.s,plan,publication['publication_id']),
                'price_plan':file_reference(self.s,result['price_plan_path'])},plan,pool,tables,quality

    def test_seventy_months_and_sixty_nine_boundaries_are_plans_not_authorization(self):
        plan=self.seed_plan();validate_history_plan(self.s,plan)
        self.assertEqual(sum(t['kind']=='month' for t in plan['tasks']),70)
        self.assertEqual(sum(t['kind']=='bridge' for t in plan['tasks']),69)
        self.assertFalse(plan['execution_authorized']);self.assertEqual(len(plan['pilots']),4)
        feb=next(t for t in plan['tasks'] if t['job_id']=='month:2023-02')
        self.assertEqual(feb['estimate']['market_sessions'],20)
        january=next(t for t in plan['tasks'] if t['job_id']=='mart:2021-01')
        self.assertIn('2020-12',january['external_context_months'])
        changed=copy.deepcopy(plan);changed['global_budget']+=1
        with self.assertRaises(ValueError):validate_history_plan(self.s,changed)

    def test_open_bridge_can_use_old_close_only_parent_without_rewriting_its_plan(self):
        left,_,_,_,_=self.published(5);right,parent,_,_,_=self.published(6)
        original=copy.deepcopy(parent);calendars=[self.f.caches['calendar']]
        plan=make_union_bridge(self.s,parent,[left['core_reference'],right['core_reference']],calendars,post_open=True)
        self.assertEqual(parent,original);self.assertNotIn('post_fields',parent)
        self.assertEqual(plan['post_fields'],['symbol','date','open','close'])
        self.assertTrue(all(t['params']['fields']==plan['post_fields'] for t in plan['tasks']))
        base=fixtures.MonthProvider()
        class OpenProvider(fixtures.MonthProvider):
            def fetch(self,method,params):
                frame=super().fetch(method,params)
                return frame.assign(open=frame.close) if method=='get_stock_daily_post' else frame
        result=UnionBridgeSession(self.s,parent,plan,provider_factory=OpenProvider).run()
        self.assertTrue(result['pass']);self.assertEqual(parent,original)

    def test_zero_request_initialization_does_not_create_month_catalogs(self):
        plan=self.seed_plan(start='2021-01',end='2021-02')
        result=run_history(self.s,plan,max_new_calls=0)
        self.assertEqual(result['global_used'],0)
        self.assertFalse((self.s.state/'market_202101_v1.duckdb').exists())

    def test_partial_annual_calendar_keeps_prior_year_and_short_month_dependencies(self):
        days=fixtures.MonthProvider.days('2023-01-01','2023-12-31')
        self.assertIn('2022-12',month_dependencies('2023-01',days))
        short=days.difference(days[(days>='2023-01-02')&(days<='2023-01-20')])
        self.assertIn('2022-12',month_dependencies('2023-02',short))

    def test_global_budget_survives_restart_and_blocks_standalone_bypass(self):
        task=task_spec('get_trade_list',{'date':['20230103'],'exchange':'SH'})
        with duckdb.connect(str(self.s.state/'synthetic_global.duckdb')) as con,Lake(month_settings(self.s,{'campaign':'market_202301_v1','period':'2023-01'})) as lake:
            guard=CollectionBudget(con,history_id='synthetic',catalog='state/synthetic_global.duckdb',total=2,max_new_calls=2)
            with guard.activate(['market_202301_v1']):
                store=TaskStore(lake,'market_202301_v1',100);store.register([task]);self.assertEqual(store.reserve(task['task_id']),1)
                store.finish_attempt(task['task_id'],1,.1,category='interface_exception')
            with self.assertRaises(ProviderError):preflight(lake.con,'market_202301_v1')
            restarted=CollectionBudget(con,history_id='synthetic',catalog='state/synthetic_global.duckdb',total=2,max_new_calls=2)
            self.assertEqual(restarted.used(),1)
            with restarted.activate(['market_202301_v1']):
                self.assertEqual(store.reserve(task['task_id']),2);self.assertEqual(restarted.used(),2)
                preflight(lake.con,'market_202301_v1')
                with self.assertRaises(ProviderError):store.reserve(task['task_id'])
                other=task_spec('get_trade_list',{'date':['20230104'],'exchange':'SH'});store.register([other])
                store.reserve(other['task_id']);self.assertEqual(restarted.used(),3)
                with self.assertRaises(ProviderError):preflight(lake.con,'market_202301_v1')
            self.assertEqual(restarted.used(),3)
            with self.assertRaises(ValueError):CollectionBudget(con,history_id='synthetic',catalog='state/synthetic_global.duckdb',total=3,max_new_calls=1)

    def test_provider_wait_releases_sql_locks_but_preserves_job_ownership(self):
        from quant_core.history_runner import history_catalog
        from quant_core.infra.locking import exclusive_catalog_lock,exclusive_file_lock,LockHeldError

        plan=self.seed_plan(start='2021-01',end='2021-01')
        ledger=history_catalog(self.s,plan)
        def inspect_locks(method,params,frame,number):
            with self.assertRaises(LockHeldError):
                with exclusive_file_lock(ledger.with_suffix(".lock")):
                    self.fail("调度任务执行期间不得重复运行同一历史计划")
            with exclusive_catalog_lock(ledger,timeout=0),duckdb.connect(str(ledger),read_only=True) as db:
                self.assertEqual(db.execute("select count(*) from collection_calls").fetchone()[0], number)
            return frame
        provider=fixtures.MonthProvider(inspect_locks)
        result=run_history(self.s,plan,selected_jobs=['month:2021-01'],max_new_calls=1,
                           provider_factory=lambda:provider)
        self.assertEqual(result["global_used"],1)
        self.assertEqual(len(provider.calls),1)
        self.assertEqual(result["jobs"]["month:2021-01"]["state"],"PENDING")

    def test_history_plan_budget_cannot_be_changed_in_place(self):
        first=self.seed_plan(start='2023-01',end='2023-02')
        with open_history(self.s,first):pass
        changed=self.seed_plan(start='2023-01',end='2023-02',global_budget=8000)
        with self.assertRaises(ValueError):
            with open_history(self.s,changed):pass

    def test_calendar_consumes_once_and_partial_run_recovers_across_chat(self):
        def remove_backfill(method,params,frame,number):
            return frame.loc[frame.symbol.ne('302132.SZ')].copy() if 'symbol' in frame else frame
        provider=fixtures.MonthProvider(remove_backfill)
        plan=self.seed_plan(start='2021-01',end='2021-02')
        jobs=['month:2021-01']
        first=run_history(self.s,plan,selected_jobs=jobs,max_new_calls=1,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(first['global_used'],1);self.assertEqual(first['jobs'][jobs[0]]['state'],'PENDING')
        second=run_history(self.s,plan,selected_jobs=jobs,max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(second['jobs'][jobs[0]]['state'],'COMPLETED')
        used=second['global_used'];before=len(provider.calls)
        replay=run_history(self.s,plan,selected_jobs=jobs,max_new_calls=0,provider_factory=lambda:self.fail('must not authenticate'))
        self.assertEqual(replay['global_used'],used);self.assertEqual(len(provider.calls),before)
        self.assertEqual(sum(m=='get_trade_cal' for m,p in provider.calls),1)
        next_month=run_history(self.s,plan,selected_jobs=['month:2021-02'],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(next_month['jobs']['month:2021-02']['state'],'COMPLETED')
        self.assertEqual(sum(m=='get_trade_cal' for m,p in provider.calls),1)

    def test_confirmed_identity_backfill_stops_before_price_requests(self):
        plan=self.seed_plan(start='2021-01',end='2021-01');provider=fixtures.MonthProvider()
        result=run_history(self.s,plan,selected_jobs=['month:2021-01'],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(result['jobs']['month:2021-01']['state'],'PAUSED')
        self.assertIn('confirmed_code_backfill',result['stopped_reason'])
        self.assertFalse(any(m in ('get_stock_daily','get_stock_daily_post') for m,p in provider.calls))

    def test_failed_request_pauses_and_explicit_resume_keeps_all_attempt_counts(self):
        fail={'remaining':1}
        def mutate(method,params,frame,number):
            if method=='get_trade_list' and fail['remaining']:
                fail['remaining']-=1;raise ProviderError('interface_exception')
            return frame.loc[frame.symbol.ne('302132.SZ')].copy() if 'symbol' in frame else frame
        provider=fixtures.MonthProvider(mutate);plan=self.seed_plan(start='2021-01',end='2021-01');job='month:2021-01'
        first=run_history(self.s,plan,selected_jobs=[job],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(first['jobs'][job]['state'],'PAUSED');used=first['global_used']
        with Lake(month_settings(self.s,{'campaign':'market_202101_v1','period':'2021-01'})) as lake:
            tasks=TaskStore(lake,'market_202101_v1',100);failed=next(t for t in tasks.tasks() if t['status']=='FAILED')
        resume_history(self.s,plan,job,retry_task=failed['task_id'])
        done=run_history(self.s,plan,selected_jobs=[job],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertEqual(done['jobs'][job]['state'],'COMPLETED');self.assertGreater(done['global_used'],used)
        with Lake(month_settings(self.s,{'campaign':'market_202101_v1','period':'2021-01'})) as lake:
            tasks=TaskStore(lake,'market_202101_v1',100)
            self.assertEqual(next(t['attempts'] for t in tasks.tasks() if t['task_id']==failed['task_id']),2)
        with self.assertRaises(ValueError):resume_history(self.s,plan,job,retry_task=failed['task_id'])

    def test_old_global_budget_is_not_a_gate_but_identity_failures_still_pause(self):
        plan=self.seed_plan(start='2021-01',end='2021-01',global_budget=1)
        provider=fixtures.MonthProvider()
        first=run_history(self.s,plan,selected_jobs=['month:2021-01'],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider)
        self.assertGreater(first['global_used'],1);self.assertFalse(first['budget_enforced'])
        replay=run_history(self.s,plan,selected_jobs=['month:2021-01'],max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:self.fail('exhausted global budget must stop before auth'))
        self.assertEqual(replay['global_used'],first['global_used']);self.assertIn('confirmed_code_backfill',replay['stopped_reason'])

    def test_new_history_reference_budgets_do_not_impose_monthly_minimum_call_counts(self):
        plan=self.seed_plan(start='2021-01',end='2021-02',global_budget=1,month_budget=1)
        validate_history_plan(self.s,plan)
        self.assertEqual((plan['global_budget'],plan['month_budget']),(1,1))

    def test_recovery_releases_only_retired_count_gates_not_quality_or_supplier_limits(self):
        plan=self.seed_plan(start='2021-01',end='2021-02')
        with open_history(self.s,plan) as store:
            store.set_job('month:2021-01','PAUSED',reason='campaign_budget_exhausted')
            store.set_job('month:2021-02','PAUSED',reason='confirmed_code_backfill')
            store.set_job('bridge:2021-01:2021-02','PAUSED',reason='new_requests_not_authorized')
            store.set_job('mart:2021-01','PAUSED',reason='client_daily_limit')
            store.recover();jobs=store.jobs()
            self.assertEqual(jobs['month:2021-01']['state'],'PENDING')
            self.assertEqual(jobs['bridge:2021-01:2021-02']['state'],'PENDING')
            self.assertEqual(jobs['month:2021-02']['state'],'PAUSED')
            self.assertEqual(jobs['mart:2021-01']['state'],'PAUSED')
            events=store.con.execute('SELECT count(*) FROM history_events').fetchone()[0]
            self.assertEqual(events,2);store.recover()
            self.assertEqual(store.con.execute('SELECT count(*) FROM history_events').fetchone()[0],events)
            self.assertEqual(store.con.execute('SELECT count(*) FROM collection_calls').fetchone()[0],0)

    def test_known_lifecycle_and_obsolete_code_conflicts_are_blocking(self):
        seed,plan,pool,_,_=self.published(5)
        with self.assertRaises(HistoryBlocked):validate_pool(self.s,plan,pool)
        only=pool.iloc[:1].copy();only['stock_code']='300114.SZ';only['trade_date']=pd.Timestamp('2026-01-05')
        with self.assertRaises(HistoryBlocked):validate_pool(self.s,plan,only)

    def test_crash_after_Core_publish_replays_without_new_business_calls(self):
        def filtered(m,p,f,n):return f.loc[f.symbol.ne('302132.SZ')].copy() if 'symbol' in f else f
        provider=fixtures.MonthProvider(filtered);plan=self.seed_plan(start='2021-01',end='2021-01')
        def crash(job,payload):raise SystemExit('synthetic_after_Core')
        with self.assertRaises(SystemExit):run_history(self.s,plan,max_new_calls=40,authorize_new_requests=True,provider_factory=lambda:provider,on_job=crash)
        before=len(provider.calls)
        replay=run_history(self.s,plan,selected_jobs=['month:2021-01'],max_new_calls=0,provider_factory=lambda:self.fail('cached month must not authenticate'))
        self.assertEqual(replay['new_business_calls'],0);self.assertEqual(len(provider.calls),before)
        self.assertEqual(replay['jobs']['month:2021-01']['state'],'COMPLETED')

    def test_cross_year_calendar_requires_full_dates_and_rejects_conflicting_sources(self):
        provider=fixtures.MonthProvider()
        with Lake(self.s) as lake:
            params={'start_date':'20240101','end_date':'20241231','exchange':'SH'}
            record=lake.save_raw('get_trade_cal',params,provider.fetch('get_trade_cal',params),provider.meta)
            ref={'kind':'lake','record':record,'method':'get_trade_cal','params':params}
        days=combined_calendar(self.s,[self.f.caches['calendar'],ref],['2023-12','2024-01'])
        self.assertIn(pd.Timestamp('2024-02-29'),days)
        with self.assertRaises(ValueError):combined_calendar(self.s,[self.f.caches['calendar']],['2023-12','2024-01'])
        with Lake(self.s) as lake:
            p={'start_date':'20230101','end_date':'20231231','exchange':'SH'};frame=provider.fetch('get_trade_cal',p);frame.loc[2,'is_trade']=1-int(frame.loc[2,'is_trade'])
            r=lake.save_raw('get_trade_cal',p,frame,provider.meta)
        with self.assertRaises(ValueError):combined_calendar(self.s,[self.f.caches['calendar'],{'kind':'lake','record':r,'method':'get_trade_cal','params':p}],['2023-12'])

    def test_union_bridge_reuses_passed_raw_and_only_plans_missing_keys(self):
        seeds=[self.published(m) for m in (5,6)];refs=[x[0]['core_reference'] for x in seeds];parent=seeds[1][1]
        plan=make_union_bridge(self.s,parent,refs,[self.f.caches['calendar']])
        provider=fixtures.MonthProvider()
        first=UnionBridgeSession(self.s,parent,plan,max_new_calls=10,authorize_new_requests=True,provider_factory=lambda:provider).run()
        self.assertTrue(first['pass'])
        reused=make_union_bridge(self.s,parent,refs,[self.f.caches['calendar']],prior_results=[first['report_reference']])
        self.assertEqual(len(reused['tasks']),0);self.assertEqual(reused['expected_keys'],reused['independent_cached_keys'])
        replay=UnionBridgeSession(self.s,parent,reused,max_new_calls=0,provider_factory=lambda:self.fail('no authentication')).run()
        self.assertTrue(replay['pass']);self.assertEqual(replay['new_business_calls'],0)

    def test_Core_revision_invalidates_only_dependent_versions_without_resetting_budget(self):
        published=[self.published(m) for m in (5,6,7)]
        seeds={'months':{x[1]['period']:x[0] for x in published},'calendars':{'2023':self.f.caches['calendar']},'unit_contract':self.f.unit}
        plan=make_history_plan(self.s,seeds,start='2023-04',end='2023-08')
        with open_history(self.s,plan) as store:
            store.set_job('mart:2023-06','COMPLETED',{'source_versions':[x[0]['core_reference'] for x in published]})
            store.set_job('bridge:2023-05:2023-06','COMPLETED',{})
            store.set_job('bridge:2023-06:2023-07','COMPLETED',{})
            seed,parent,pool,tables,quality=published[1]
            publication=publish_month_candidate(self.s,tables,quality|{'synthetic_review_revision':1})
            revised=seed|{'core_reference':core_reference(self.s,parent,publication['publication_id'])}
            changed=store.revise('2023-06',revised,reason='synthetic reviewed revision')
            self.assertIn('mart:2023-06',changed);self.assertIn('bridge:2023-05:2023-06',changed)
            self.assertEqual(store.jobs()['month:2023-05']['state'],'REUSED')
            self.assertNotIn('bridge:2023-04:2023-05',changed)

    def test_V2_storage_replay_is_separate_and_queries_an_explicit_manifest(self):
        case=labels_fixtures.LabelsV2Tests();case.setUp();frame,quality=case.build()
        first=publish_labels_v2(self.s,frame,quality);second=publish_labels_v2(self.s,frame,quality)
        self.assertEqual(first['selection'],second['selection']);self.assertEqual(second['snapshot']['created_partitions'],0)
        result=query_labels_v2(self.s,first['selection'],'SELECT count(*) n,count(actual_exit_return_v2) actual FROM labels_v2.dataset')
        self.assertEqual(result.iloc[0].n,1);self.assertEqual(result.iloc[0].actual,0)
        self.assertFalse((self.s.state/'cross_month_202301.duckdb').exists())
        with self.assertRaises(ValueError):query_labels_v2(self.s,first['selection'],'DELETE FROM labels_v2.dataset')

    def test_outer_boundary_does_not_require_a_later_IPO_but_cannot_omit_pair_symbols(self):
        # 春节短月可使20日窗口跨两条边界；五月IPO在更早的三四月本来就无业务键。
        refs=[{'period':p,'publication_id':p} for p in ('2023-03','2023-04','2023-05','2023-06')]
        pair_codes={p:({'000001.SZ'} if p<'2023-05' else {'000001.SZ','000003.SZ'}) for p in (r['period'] for r in refs)}
        def core(_,ref):return {'universe':pd.DataFrame({'stock_code':sorted(pair_codes[ref['period']])})},{}
        def bundle(omit=False):
            results=[]
            for index,(a,b) in enumerate(zip(refs,refs[1:])):
                codes=sorted(pair_codes[a['period']]|pair_codes[b['period']])
                if omit and index==0:codes=[]
                report={'status':'PASS','pass':True,'plan':{'kind':'adjusted_union_bridge_v2','source_versions':[a,b],
                    'symbols':codes,'start':pd.Period(a['period']).start_time.strftime('%Y%m%d'),
                    'end':pd.Period(b['period']).end_time.strftime('%Y%m%d'),'calendar_references':[self.f.caches['calendar']]},
                    'aggregate_comparison':{'pass':True,'stock_count':len(codes)}}
                results.append(file_reference(self.s,immutable_report(self.s,'synthetic_union_evidence',report)))
            return file_reference(self.s,immutable_report(self.s,'synthetic_union_bundle',
                {'kind':'adjusted_bridge_bundle_v1','source_versions':refs,'results':results}))
        report={'source_versions':refs,'target_period':'2023-05','bridge_target_symbols':['000001.SZ','000003.SZ'],
            'market_calendar':fixtures.MonthProvider.days('2023-01-01','2023-12-31').strftime('%Y%m%d').tolist(),
            'adjustment_bridge_reference':bundle()}
        with patch('quant_core.cross_storage.read_core_reference',side_effect=core):
            require_bridge(self.s,report)
            with self.assertRaises(ValueError):require_bridge(self.s,report|{'adjustment_bridge_reference':bundle(omit=True)})


if __name__=='__main__':unittest.main()
