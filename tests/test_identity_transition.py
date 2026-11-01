"""唯一已确认代码切换月：保留有效旧/新代码、独立价态证明及原始版本。"""
import copy
import unittest
from unittest.mock import patch

import pandas as pd

import test_market_month as fixtures
from quant_core.bulk_capacity import PLAIN_FIELDS
from quant_core.bulk_month import load_month_plan,month_settings,fingerprint
from quant_core.bulk_month_dataset import build_month_candidate,month_inputs
from quant_core.cross_storage import core_reference
from quant_core.history_plan import make_history_plan
from quant_core.history_runner import run_history,resume_history
from quant_core.identity_alias import (OLD,ALIAS,EFFECTIVE,OFFICIAL_URL,TRANSITION_POLICY,
    make_resolution,make_transition_resolution,read_resolution,canonical_pool)
from quant_core.lake import Lake,sha256
from quant_core.market_cache import catalog_references
from quant_core.market_month import immutable_report,file_reference
from quant_core.post_open_core import build_open_core


class TransitionProvider(fixtures.MonthProvider):
    @staticmethod
    def days(start,end):
        return fixtures.MonthProvider.days(start,end).difference(pd.to_datetime(['2025-02-03','2025-02-04']))

    def fetch(self,method,params):
        frame=super().fetch(method,params)
        if method in ('get_trade_list','get_suspended_list','get_st_list'):
            old=frame.loc[frame.symbol.eq(ALIAS)].copy();old['symbol']=OLD
            if method=='get_trade_list':old=old.loc[pd.to_datetime(old.date)<EFFECTIVE]
            frame=pd.concat([frame,old],ignore_index=True)
        if method in ('get_stock_daily','get_stock_daily_post'):
            frame=frame.loc[~(frame.symbol.eq(OLD)&pd.to_datetime(frame.date).ge(EFFECTIVE))].copy()
        if method=='get_stock_daily_post' and 'open' in params.get('fields',[]):frame['open']=10.
        return frame


class IdentityTransitionTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MarketMonthTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.s=self.f.settings
        self.provider=TransitionProvider()
        with Lake(self.s) as lake:
            params={'start_date':'20250101','end_date':'20251231','exchange':'SH'}
            lake.save_raw('get_trade_cal',params,self.provider.fetch('get_trade_cal',params),self.provider.meta)
        calendar=next(r for r in catalog_references(self.s,['catalog.duckdb']) if r['params']['start_date']=='20250101')
        seeds={'months':{},'calendars':{'2025':calendar},'unit_contract':self.f.unit,'source_catalogs':['catalog.duckdb']}
        self.history=make_history_plan(self.s,seeds,start='2025-02',end='2025-02')
        result=run_history(self.s,self.history,selected_jobs=['month:2025-02'],post_open=True,provider_factory=lambda:self.provider)
        self.assertIn('confirmed_code_backfill',result['stopped_reason'])
        self.bootstrap=result['jobs']['month:2025-02']['payload']['bootstrap']
        paths=[]
        for path in self.s.reports.glob('market_month_prices_*.json'):
            import json
            if json.loads(path.read_text(encoding='utf-8'))['bootstrap']==self.bootstrap:paths.append(path)
        self.assertEqual(len(paths),1);self.parent_ref=file_reference(self.s,paths[0]);self.parent,self.pool=load_month_plan(self.s,paths[0])
        self.pool_sha=sha256(self.s.warehouse/self.parent['source']['pool_path'])
        pdf=self.s.reports/'synthetic_transition_notice.pdf';pdf.write_bytes(b'%PDF-synthetic identity transition')
        guard=patch('quant_core.identity_alias.OFFICIAL_SHA',sha256(pdf));guard.start();self.addCleanup(guard.stop)
        official={'source_url':OFFICIAL_URL,'document':file_reference(self.s,pdf),'old_code':OLD,'new_code':ALIAS,
            'effective_date':EFFECTIVE,'same_issuer':True,'share_carryover':True}
        self.official=file_reference(self.s,immutable_report(self.s,'synthetic_transition_official',official));self.probes=[]
        for code in (OLD,ALIAS):
            for method in ('get_stock_daily','get_stock_daily_post'):
                params={'symbol':[code],'start_date':'20250201','end_date':'20250228',
                    'fields':[] if method=='get_stock_daily' else ['symbol','date','open','close'],'indicator':'','st':True}
                self.probes.append(self.raw(method,params,self.provider.fetch(method,params)))
        self.resolution=make_transition_resolution(self.s,self.parent_ref,self.official,self.probes)
        self.reference=file_reference(self.s,immutable_report(self.s,'synthetic_transition_resolution',self.resolution))

    def raw(self,method,params,frame):
        with Lake(month_settings(self.s,self.parent)) as lake:record=lake.save_raw(method,params,frame,self.provider.meta)
        return {'record':record,'method':method,'params':params}

    def changed(self,method,mutate):
        result=copy.deepcopy(self.probes);idx=next(i for i,r in enumerate(result) if r['method']==method and r['params']['symbol']==[ALIAS])
        params=result[idx]['params'];result[idx]=self.raw(method,params,mutate(self.provider.fetch(method,params)))
        return result

    def test_effective_date_keeps_eight_old_and_ten_new_days_without_duplicate_identity(self):
        self.assertEqual(read_resolution(self.s,self.reference),self.resolution)
        result=canonical_pool(self.pool,self.resolution,self.reference)
        self.assertEqual(len(result),len(self.pool)-8)
        known=result.loc[result.security_id.eq('SZSE:300114')]
        self.assertEqual(known.groupby('stock_code').size().to_dict(),{OLD:8,ALIAS:10})
        self.assertTrue(known.loc[known.trade_date.lt(EFFECTIVE),'stock_code'].eq(OLD).all())
        self.assertTrue(known.loc[known.trade_date.ge(EFFECTIVE),'stock_code'].eq(ALIAS).all())
        self.assertFalse(result.duplicated(['security_id','trade_date']).any())
        self.assertEqual(self.resolution['kind'],TRANSITION_POLICY)
        self.assertEqual(self.resolution['comparisons']['get_stock_daily_post']['fields'],['open','close'])
        self.assertEqual(sha256(self.s.warehouse/self.parent['source']['pool_path']),self.pool_sha)

    def test_missing_quotes_overlap_revisions_and_boundary_scale_resets_cannot_resolve(self):
        cases=[('get_stock_daily_post',lambda f:f.assign(open=f.open*2)),
               ('get_stock_daily_post',lambda f:f.assign(close=f.close.where(f.date.lt('20250217'),f.close*2),open=f.open.where(f.date.lt('20250217'),f.open*2))),
               ('get_stock_daily',lambda f:f.assign(pre_close=f.pre_close.where(f.date.ne('20250217'),f.pre_close+.01))),
               ('get_stock_daily_post',lambda f:f.iloc[:-1])]
        for method,mutate in cases:
            with self.subTest(method=method),self.assertRaises(ValueError):
                make_transition_resolution(self.s,self.parent_ref,self.official,self.changed(method,mutate))
        with self.assertRaises(ValueError):make_resolution(self.s,self.parent_ref,self.official,self.probes)

    def test_state_conflict_and_other_identity_warning_still_block(self):
        parent=copy.deepcopy(self.parent);idx=next(i for i,r in enumerate(parent['reuse']) if r['method']=='get_st_list')
        ref=parent['reuse'][idx];data=self.provider.fetch(ref['method'],ref['params']);data.loc[data.symbol.eq(ALIAS),'is_st']=True
        parent['reuse'][idx]=self.raw(ref['method'],ref['params'],data)|{'task_id':ref['task_id']}
        parent['fingerprint']=fingerprint({k:v for k,v in parent.items() if k!='fingerprint'})
        reference=file_reference(self.s,immutable_report(self.s,'market_month_prices',parent))
        with self.assertRaises(ValueError):make_transition_resolution(self.s,reference,self.official,self.probes)
        pool=self.pool.copy();pool.loc[pool.stock_code.eq(OLD),'identity_warning']=True
        with self.assertRaises(ValueError):canonical_pool(pool,self.resolution,self.reference)

    def test_existing_month_pipeline_publishes_valid_codes_and_open_then_zero_request_replays(self):
        resume_history(self.s,self.history,'month:2025-02',identity_resolution=self.reference)
        result=run_history(self.s,self.history,selected_jobs=['month:2025-02'],post_open=True,provider_factory=lambda:self.provider)
        self.assertIsNone(result['stopped_reason']);payload=result['jobs']['month:2025-02']['payload']
        plan,pool=load_month_plan(self.s,self.s.warehouse/payload['price_plan']['path']);tables,q=build_month_candidate(self.s,plan,pool)
        self.assertTrue(q['structural_pass']);self.assertEqual(len(tables['universe']),len(self.pool)-8)
        self.assertFalse(tables['daily_prices'].duplicated(['security_id','trade_date']).any())
        records,_,_,_,_=month_inputs(self.s,plan)
        references=[{'record':record,'method':meta['method'],'params':meta['params']} for frame,meta,task,record in records if meta['method']=='get_stock_daily_post']
        frame,quality=build_open_core(self.s,payload['core_reference'],references)
        self.assertTrue(quality['financial_pass']);self.assertEqual(quality['verified_open_rows'],len(pool))
        replay=run_history(self.s,self.history,selected_jobs=['month:2025-02'],max_new_calls=0,provider_factory=lambda:self.fail('no duplicate requests'))
        self.assertEqual(replay['new_business_calls'],0);self.assertEqual(replay['global_used'],result['global_used'])
        self.assertEqual(sha256(self.s.warehouse/self.parent['source']['pool_path']),self.pool_sha)


if __name__=='__main__':unittest.main()
