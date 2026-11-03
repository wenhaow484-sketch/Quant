"""合成Raw增量、独立桥接、新月字段契约与持久预算兼容。"""
import copy
import unittest

import pandas as pd

import test_market_month as fixtures
from quant_core.bulk_month import load_month_plan,month_settings
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate
from quant_core.bulk_quality import validate_response
from quant_core.cross_storage import core_reference
from quant_core.history_plan import make_history_plan,validate_history_plan
from quant_core.history_runner import run_history
from quant_core.history_bridge import make_union_bridge
from quant_core.lake import Lake,sha256
from quant_core.market_month import make_market_plan,save_market_plan,file_reference,immutable_report
from quant_core.open_returns_storage import history_companion_plan
from quant_core.bulk_tasks import monthly_quote_tasks,POST_OPEN_VERIFIED_BATCH
from quant_core.bulk_month import validate_month_scope
from quant_core.provider import ProviderError
from quant_core.post_open_core import build_open_core,publish_open_core,read_open_core,query_open_core,open_bridge,read_open_bridge,consistent_same_bar_adjustment


class OpenProvider(fixtures.MonthProvider):
    def fetch(self,method,params):
        frame=super().fetch(method,params)
        # 此夹具没有代码回填案例；相关真实单例由既有identity_alias测试独立验证。
        if 'symbol' in frame:frame=frame.loc[~frame.symbol.eq('302132.SZ')].copy()
        if method=='get_stock_daily_post' and ('open' in (params.get('fields') or [])):frame['open']=10.
        return frame


class OpenCoreTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MarketMonthTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.s=self.f.settings
        self.provider=OpenProvider()

    def publish_base(self,month=5,post_open=False):
        plan=make_market_plan(self.s,2023,month,caches=self.f.caches,budget=100,unit_contract=self.f.unit,post_open=post_open)
        result=self.f.execute(save_market_plan(self.s,plan),provider=self.provider)
        prices,pool=load_month_plan(self.s,result['price_plan_path']);tables,q=build_month_candidate(self.s,prices,pool)
        published=publish_month_candidate(self.s,tables,q)
        return core_reference(self.s,prices,published['publication_id']),prices,pool

    def raw(self,params,frame):
        with Lake(self.s) as lake:record=lake.save_raw('get_stock_daily_post',params,frame,{'sdk_version':'synthetic'})
        return {'record':record,'method':'get_stock_daily_post','params':params}

    def input_raw(self,month=5,code='000001.SZ',open_price=10.,close=10.):
        params={'symbol':[code],'start_date':f'2023{month:02d}01','end_date':pd.Period(f'2023-{month:02d}').end_time.strftime('%Y%m%d'),
            'fields':['symbol','date','open','close'],'st':True,'indicator':''}
        return self.raw(params,self.provider.fetch('get_stock_daily_post',params).assign(open=open_price,close=close))

    def test_partial_increment_preserves_old_core_and_never_derives_missing_open(self):
        base,plan,pool=self.publish_base();digest=sha256(self.s.warehouse/base['manifest']['path'])
        frame,q=build_open_core(self.s,base,[self.input_raw()]);self.assertEqual(q['verified_open_rows'],20)
        self.assertFalse(q['coverage_complete']);self.assertEqual(len(frame),len(pool))
        selected=publish_open_core(self.s,frame,q);tables,_,_=read_open_core(self.s,selected)
        self.assertEqual(tables['post_open'].open_post.notna().sum(),20)
        self.assertTrue(tables['post_open'].loc[tables['post_open'].stock_code.ne('000001.SZ'),'open_post'].isna().all())
        self.assertEqual(sha256(self.s.warehouse/base['manifest']['path']),digest)
        repeated=publish_open_core(self.s,frame,q);self.assertEqual(selected,repeated)
        result=query_open_core(self.s,selected,'SELECT count(*) AS n, count(open_post) AS opens FROM post_open_core.adjusted_prices').iloc[0]
        self.assertEqual((result.n,result.opens),(len(pool),20))
        with self.assertRaises(ValueError):query_open_core(self.s,selected,'DROP TABLE x')

    def test_wrong_scale_close_revision_or_conflicting_raw_cannot_publish(self):
        base,_,_=self.publish_base()
        for price,close in ((20.,10.),(20.,20.)):
            frame,q=build_open_core(self.s,base,[self.input_raw(open_price=price,close=close)])
            self.assertFalse(q['financial_pass']);self.assertTrue(frame.open_post.isna().all())
            with self.assertRaises(ValueError):publish_open_core(self.s,frame,q)
        with self.assertRaises(ValueError):build_open_core(self.s,base,[self.input_raw(),self.input_raw(open_price=11.)])

    def test_empty_extension_is_readable_but_all_open_labels_remain_unverified(self):
        base,_,pool=self.publish_base();frame,q=build_open_core(self.s,base,[])
        self.assertEqual(q['verified_open_rows'],0);self.assertTrue(frame.open_post.isna().all())
        selected=publish_open_core(self.s,frame,q);data,quality,_=read_open_core(self.s,selected)
        self.assertEqual(len(data['post_open']),len(pool));self.assertFalse(quality['coverage_complete'])

    def test_independent_bridge_is_bound_to_open_versions_and_both_price_fields(self):
        core_refs=[]
        for month in (5,6):
            base,_,_=self.publish_base(month);frame,q=build_open_core(self.s,base,[self.input_raw(month)])
            core_refs.append(publish_open_core(self.s,frame,q))
        params={'symbol':['000001.SZ'],'start_date':'20230501','end_date':'20230630','fields':['symbol','date','open','close'],'indicator':'','st':True}
        probe=self.raw(params,self.provider.fetch('get_stock_daily_post',params))
        days=self.provider.days('2023-01-01','2023-12-31');report=open_bridge(self.s,core_refs,probe,days)
        self.assertEqual(report['verified_keys'],40);self.assertEqual(report['maximum_price_differences']['open_post'],0.)
        ref=file_reference(self.s,immutable_report(self.s,'synthetic_open_bridge',report));self.assertEqual(read_open_bridge(self.s,ref,days),report)
        changed=self.raw(params,self.provider.fetch('get_stock_daily_post',params).assign(open=20.))
        with self.assertRaises(ValueError):open_bridge(self.s,core_refs,changed,days)
        with self.assertRaises(ValueError):read_open_bridge(self.s,ref,days[:-1])

    def test_future_history_bridge_collects_open_and_close_in_one_request(self):
        bases=[];owner=None
        for month in (5,6):
            base,owner,_=self.publish_base(month,post_open=True);bases.append(base)
        plan=make_union_bridge(self.s,owner,bases,[self.f.caches['calendar']])
        self.assertTrue(all(t['params']['fields']==['symbol','date','open','close'] for t in plan['tasks']))
        self.assertTrue(all(len(t['params']['symbol'])<=500 for t in plan['tasks']))

    def test_verified_open_bridge_raw_replays_into_union_without_new_requests(self):
        from quant_core.history_bridge import UnionBridgeSession
        bases=[];opened=[];owner=None;codes=set()
        for month in (5,6):
            base,owner,pool=self.publish_base(month);bases.append(base);codes.update(pool.stock_code)
            params={'symbol':sorted(set(pool.stock_code)),'start_date':f'2023{month:02d}01',
                'end_date':pd.Period(f'2023-{month:02d}').end_time.strftime('%Y%m%d'),
                'fields':['symbol','date','open','close'],'indicator':'','st':True}
            raw=self.raw(params,self.provider.fetch('get_stock_daily_post',params))
            frame,quality=build_open_core(self.s,base,[raw]);opened.append(publish_open_core(self.s,frame,quality))
        params={'symbol':sorted(codes),'start_date':'20230501','end_date':'20230630',
            'fields':['symbol','date','open','close'],'indicator':'','st':True}
        probe=self.raw(params,self.provider.fetch('get_stock_daily_post',params));days=self.provider.days('2023-01-01','2023-12-31')
        checked=open_bridge(self.s,opened,probe,days);ref=file_reference(self.s,immutable_report(self.s,'synthetic_full_open_bridge',checked))
        plan=make_union_bridge(self.s,owner,bases,[self.f.caches['calendar']],prior_results=[ref],post_open=True)
        self.assertEqual(plan['tasks'],[]);self.assertEqual(plan['independent_cached_keys'],plan['expected_keys'])
        result=UnionBridgeSession(self.s,owner,plan,provider_factory=lambda:self.fail('cached union must not authenticate')).run()
        self.assertTrue(result['pass']);self.assertEqual(result['new_business_calls'],0)

    def test_new_month_profile_checks_open_field_and_independent_open_values(self):
        base,plan,pool=self.publish_base(post_open=True)
        post=[t for t in plan['tasks'] if t['method']=='get_stock_daily_post']
        self.assertTrue(all(t['params']['fields']==['symbol','date','open','close'] for t in post))
        task=post[0];frame=self.provider.fetch(task['method'],task['params']).drop(columns='open')
        self.assertFalse(validate_response(task['method'],task['params'],{},frame)['pass'])
        frame=self.provider.fetch(task['method'],task['params']);frame['open']=float('nan')
        self.assertFalse(validate_response(task['method'],task['params'],{},frame)['pass'])
        # 已完成任务也必须保留每个独立校验块的证据，不能只检查COMPLETED。
        with Lake(month_settings(self.s,plan)) as lake:
            key='independent:get_stock_daily_post:'+plan['validation_tasks'][-1]
            lake.con.execute('DELETE FROM month_checks WHERE check_id=?',[key])
        _,quality=build_month_candidate(self.s,plan,pool)
        self.assertFalse(quality['execution_complete'])

    def test_four_decimal_rounding_intervals_pass_but_real_price_errors_fail(self):
        ordinary=[[9.99,10.,11.,9.]];factor=1.234567
        adjusted=[[round(v*factor,4) for v in ordinary[0]]]
        self.assertTrue(consistent_same_bar_adjustment(adjusted,ordinary)[0])
        adjusted[0][0]+=.001
        self.assertFalse(consistent_same_bar_adjustment(adjusted,ordinary)[0])

    def test_new_field_profile_stays_inside_its_independently_verified_capacity(self):
        codes=[f'{600000+i:06d}.SH' for i in range(POST_OPEN_VERIFIED_BATCH+50)];days=self.provider.days('2023-05-01','2023-05-31')
        pool=pd.DataFrame([(c,d) for c in codes for d in days],columns=['stock_code','trade_date'])
        tasks=monthly_quote_tasks(pool,days,batch_size=1000,start='20230501',end='20230531',method='get_stock_daily_post',post_open=True)
        self.assertEqual([len(t['params']['symbol']) for t in tasks],[POST_OPEN_VERIFIED_BATCH,50])
        params=tasks[0]['params']|{'symbol':codes[:POST_OPEN_VERIFIED_BATCH+1]}
        with self.assertRaises(ProviderError):validate_month_scope('get_stock_daily_post',params,set(codes),plan={'kind':'market_month_prices_v1','period':'2023-05','post_fields':['symbol','date','open','close']})

    def test_history_profile_survives_restart_without_modifying_frozen_plan_or_budget(self):
        seeds={'months':{},'calendars':{'2023':self.f.caches['calendar']},'unit_contract':self.f.unit,'source_catalogs':['catalog.duckdb']}
        history=make_history_plan(self.s,seeds,start='2023-05',end='2023-06');frozen=copy.deepcopy(history)
        first=run_history(self.s,history,selected_jobs=['month:2023-05'],post_open=True,max_new_calls=1,
            authorize_new_requests=True,provider_factory=lambda:self.provider)
        self.assertEqual(first['global_used'],1)
        result=run_history(self.s,history,selected_jobs=['month:2023-05'],max_new_calls=32,
            authorize_new_requests=True,provider_factory=lambda:self.provider)
        self.assertEqual(result['jobs']['month:2023-05']['state'],'COMPLETED');self.assertGreater(result['global_used'],1)
        self.assertTrue(all('open' in p['fields'] for m,p in self.provider.calls if m=='get_stock_daily_post'))
        self.assertEqual(history,frozen);validate_history_plan(self.s,history)
        replay=run_history(self.s,history,selected_jobs=['month:2023-05'],post_open=True,max_new_calls=0,
            provider_factory=lambda:self.fail('completed replay may not authenticate'))
        self.assertEqual(replay['new_business_calls'],0);self.assertEqual(replay['global_used'],result['global_used'])
        companion=history_companion_plan(self.s,history,current_selections={},calendars=seeds['calendars'],horizons=[5,10,20,30])
        self.assertEqual(companion['parent_history_fingerprint'],history['fingerprint']);self.assertEqual(companion['months'][0]['maximum_exit_offset'],31)
        self.assertFalse(companion['execution_authorized'])

    def test_companion_rejects_duplicate_field_versions_or_a_revised_base(self):
        base,_,_=self.publish_base();frame,q=build_open_core(self.s,base,[self.input_raw()]);extension=publish_open_core(self.s,frame,q)
        seeds={'months':{},'calendars':{'2023':self.f.caches['calendar']},'unit_contract':self.f.unit,'source_catalogs':['catalog.duckdb']}
        history=make_history_plan(self.s,seeds,start='2023-05',end='2023-06')
        with self.assertRaisesRegex(ValueError,'同月只能'):
            history_companion_plan(self.s,history,current_selections={},calendars=seeds['calendars'],open_core_references=[extension,extension])
        revised=copy.deepcopy(base);revised['publication_id']='synthetic-revised-publication'
        with self.assertRaisesRegex(ValueError,'其他基础Core版本'):
            history_companion_plan(self.s,history,current_selections={'2023-05':{'core_reference':revised}},calendars=seeds['calendars'],open_core_references=[extension])
