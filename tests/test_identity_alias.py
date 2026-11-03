"""单一历史别名的官方证据、价态冲突、精确派生及原预算恢复；全部合成。"""
import copy
import json
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

import test_market_month as fixtures
from quant_core.bulk_month import load_month_plan,month_settings
from quant_core.bulk_tasks import TaskStore
from quant_core.config import within_root
from quant_core.history_plan import make_history_plan
from quant_core.history_runner import run_history,open_history,resume_history
from quant_core.identity_alias import make_resolution,read_resolution,canonical_pool,quarantine_alias_prices,OLD,ALIAS,EFFECTIVE,POLICY,OFFICIAL_URL
from quant_core.lake import Lake,sha256,parquet_new
from quant_core.market_month import immutable_report,file_reference,read_json_reference,load_market_price_plan


class AliasProvider(fixtures.MonthProvider):
    def fetch(self,method,params):
        frame=super().fetch(method,params)
        if method in ('get_trade_list','get_suspended_list','get_st_list'):
            old=frame.loc[frame.symbol.eq(ALIAS)].copy();old['symbol']=OLD
            frame=pd.concat([frame,old],ignore_index=True)
        return frame


class IdentityAliasTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.MarketMonthTests();self.f.setUp();self.addCleanup(self.f.doCleanups);self.s=self.f.settings
        self.provider=AliasProvider()
        seeds={'months':{},'calendars':{'2023':self.f.caches['calendar']},'unit_contract':self.f.unit,'source_catalogs':['catalog.duckdb']}
        self.history=make_history_plan(self.s,seeds,start='2023-05',end='2023-06')
        result=run_history(self.s,self.history,selected_jobs=['month:2023-05'],max_new_calls=32,
            authorize_new_requests=True,provider_factory=lambda:self.provider)
        self.assertIn('confirmed_code_backfill',result['stopped_reason'])
        self.before_calls=result['global_used'];self.bootstrap=result['jobs']['month:2023-05']['payload']['bootstrap']
        prices=[]
        for path in self.s.reports.glob('market_month_prices_*.json'):
            value=json.loads(path.read_text(encoding='utf-8'))
            if value['bootstrap']==self.bootstrap:prices.append(path)
        self.assertEqual(len(prices),1);self.parent_ref=file_reference(self.s,prices[0]);self.parent,self.pool=load_month_plan(self.s,prices[0])
        pdf=self.s.reports/'synthetic_notice.pdf';pdf.write_bytes(b'%PDF-synthetic identity fixture')
        self.sha_patch=patch('quant_core.identity_alias.OFFICIAL_SHA',sha256(pdf));self.sha_patch.start();self.addCleanup(self.sha_patch.stop)
        self.official={'source_url':OFFICIAL_URL,'document':file_reference(self.s,pdf),'old_code':OLD,'new_code':ALIAS,
            'effective_date':EFFECTIVE,'same_issuer':True,'share_carryover':True}
        self.official_ref=file_reference(self.s,immutable_report(self.s,'synthetic_identity_official',self.official))
        self.probes=[]
        for code in (OLD,ALIAS):
            for method in ('get_stock_daily','get_stock_daily_post'):
                params={'symbol':[code],'start_date':'20230501','end_date':'20230531',
                    'fields':[] if method=='get_stock_daily' else ['symbol','date','close'],'indicator':'','st':True}
                self.probes.append(self.raw(method,params,self.provider.fetch(method,params)))
        self.resolution=make_resolution(self.s,self.parent_ref,self.official_ref,self.probes)
        self.ref=file_reference(self.s,immutable_report(self.s,'synthetic_identity_resolution',self.resolution))

    def raw(self,method,params,frame):
        with Lake(month_settings(self.s,self.parent)) as lake:record=lake.save_raw(method,params,frame,{'sdk_version':'synthetic'})
        return {'record':record,'method':method,'params':params}

    def changed_probe(self,method,mutate):
        probes=copy.deepcopy(self.probes)
        index=next(i for i,r in enumerate(probes) if r['method']==method and r['params']['symbol']==[ALIAS])
        params=probes[index]['params'];frame=self.provider.fetch(method,params);probes[index]=self.raw(method,params,mutate(frame))
        return probes

    def test_proof_requires_both_codes_and_separate_price_families(self):
        self.assertEqual(read_resolution(self.s,self.ref),self.resolution)
        with self.assertRaises(ValueError):make_resolution(self.s,self.parent_ref,self.official_ref,self.probes[:-1])
        with self.assertRaises(ValueError):make_resolution(self.s,self.parent_ref,self.official_ref,self.probes+[self.probes[0]])

    def test_bridge_alias_requires_resolution_scope_and_exact_same_day_price(self):
        params=self.probes[1]['params']
        expected=self.provider.fetch('get_stock_daily_post',params).rename(columns={'symbol':'stock_code','date':'trade_date','close':'close_post'})
        expected['trade_date']=pd.to_datetime(expected.trade_date.astype(str),format='mixed')
        probe=expected.copy();probe['stock_code']=ALIAS
        quality=file_reference(self.s,immutable_report(self.s,'synthetic_core_quality',{'source':{'identity_resolution':self.ref}}))
        kept,records=quarantine_alias_prices(self.s,[{'quality':quality}],expected,probe,columns=['close_post'])
        self.assertTrue(kept.empty);self.assertEqual(len(records),len(probe));self.assertEqual(records[0]['canonical_key'][0],OLD)
        changed=probe.copy();changed.loc[changed.index[0],'close_post']+=.01
        with self.assertRaisesRegex(ValueError,'不一致'):
            quarantine_alias_prices(self.s,[{'quality':quality}],expected,changed,columns=['close_post'])
        # 未提供证据或同日有效代码不在池中时，额外键仍留待质量门拒绝。
        kept,records=quarantine_alias_prices(self.s,[],expected,probe,columns=['close_post'])
        self.assertEqual(len(kept),len(probe));self.assertFalse(records)
        kept,records=quarantine_alias_prices(self.s,[{'quality':quality}],expected.iloc[1:],probe.iloc[[0]],columns=['close_post'])
        self.assertEqual(len(kept),1);self.assertFalse(records)

    def test_bridge_open_must_match_even_when_close_matches_and_identity_loader_revalidates(self):
        from quant_core.return_identity import load_identity_evidence
        evidence=load_identity_evidence(self.s,[self.ref])
        self.assertEqual(evidence['period_evidence'][self.parent['period']],self.ref['sha256'])
        with self.assertRaisesRegex(ValueError,'重复'):load_identity_evidence(self.s,[self.ref,self.ref])
        expected=self.provider.fetch('get_stock_daily_post',self.probes[1]['params']).rename(
            columns={'symbol':'stock_code','date':'trade_date','close':'close_post'})
        expected['trade_date']=pd.to_datetime(expected.trade_date.astype(str),format='mixed')
        expected['open_post']=expected.close_post*.99;probe=expected.copy();probe['stock_code']=ALIAS
        quality=file_reference(self.s,immutable_report(self.s,'synthetic_core_quality',{'source':{'identity_resolution':self.ref}}))
        self.assertTrue(quarantine_alias_prices(self.s,[{'quality':quality}],expected,probe,columns=['open_post','close_post'])[0].empty)
        probe.loc[probe.index[0],'open_post']+=.01
        with self.assertRaisesRegex(ValueError,'不一致'):
            quarantine_alias_prices(self.s,[{'quality':quality}],expected,probe,columns=['open_post','close_post'])

    def test_selected_mart_automatically_uses_bound_core_identity_evidence(self):
        from quant_core.cross_storage import build_selected_mart
        from quant_core.cross_month import IDENTITY_POLICY
        resume_history(self.s,self.history,'month:2023-05',identity_resolution=self.ref)
        result=run_history(self.s,self.history,selected_jobs=['month:2023-05'],provider_factory=lambda:self.provider)
        self.assertIsNone(result['stopped_reason'])
        selected=result['jobs']['month:2023-05']['payload']['core_reference']
        days=self.provider.days('2023-01-01','2023-12-31')
        frame,report=build_selected_mart(self.s,[selected],days,target_period='2023-05')
        self.assertEqual(report['policy_version'],IDENTITY_POLICY)
        self.assertEqual(report['return_identity_evidence']['references'],[self.ref])
        self.assertTrue(frame.loc[frame.stock_code.eq(OLD),'security_id'].eq('SZSE:300114').all())
        self.assertNotIn(ALIAS,set(frame.stock_code))

    def test_obsolete_alias_scope_is_only_readable_cache_and_never_a_new_request(self):
        from quant_core.bulk_month import validate_month_scope
        from quant_core.provider import ProviderError
        params=self.probes[0]['params']|{'symbol':[OLD,ALIAS]}
        plan=self.parent|{'source':self.parent['source']|{'identity_resolution':self.ref},'reuse_identity_alias_cache':True}
        symbols=set(self.pool.stock_code)-{ALIAS}
        validate_month_scope('get_stock_daily',params,symbols,plan=plan,cached_identity_alias=True)
        with self.assertRaises(ProviderError):validate_month_scope('get_stock_daily',params,symbols,plan=plan)
        with self.assertRaises(ProviderError):
            validate_month_scope('get_stock_daily',params,symbols,plan=plan|{'reuse_identity_alias_cache':False},cached_identity_alias=True)
        with self.assertRaises(ProviderError):
            validate_month_scope('get_stock_daily',params|{'symbol':[OLD,ALIAS,'688999.SH']},symbols,plan=plan,cached_identity_alias=True)

    def test_price_conflicts_include_uniform_post_scale_and_single_bar_revision(self):
        for method,change in [('get_stock_daily',lambda f:f.assign(close=f.close+.01)),
                              ('get_stock_daily_post',lambda f:f.assign(close=f.close*2))]:
            with self.subTest(method=method):
                with self.assertRaisesRegex(ValueError,'价格冲突'):make_resolution(self.s,self.parent_ref,self.official_ref,self.changed_probe(method,change))
        # 新的未采用修订不改变已明确选择的旧批次。
        self.assertEqual(read_resolution(self.s,self.ref),self.resolution)

    def test_official_date_and_original_document_are_bound(self):
        wrong=self.official|{'effective_date':'2024-02-17'}
        ref=file_reference(self.s,immutable_report(self.s,'synthetic_wrong_official',wrong))
        with self.assertRaises(ValueError):make_resolution(self.s,self.parent_ref,ref,self.probes)
        within_root(self.s.warehouse,self.official['document']['path']).write_bytes(b'changed fixture')
        with self.assertRaises(ValueError):read_resolution(self.s,self.ref)

    def test_state_unknown_or_conflict_cannot_authorize_merging(self):
        parent=copy.deepcopy(self.parent)
        index=next(i for i,r in enumerate(parent['reuse']) if r['method']=='get_st_list')
        r=parent['reuse'][index];frame=self.provider.fetch(r['method'],r['params'])
        frame.loc[frame.symbol.eq(ALIAS),'is_st']=True
        parent['reuse'][index]=self.raw(r['method'],r['params'],frame)|{'task_id':r['task_id']}
        # 重封普通计划，只改变输入状态来源；身份门仍必须独立发现值冲突。
        from quant_core.bulk_month import fingerprint
        parent['fingerprint']=fingerprint({k:v for k,v in parent.items() if k!='fingerprint'})
        ref=file_reference(self.s,immutable_report(self.s,'market_month_prices',parent))
        with self.assertRaisesRegex(ValueError,'状态证据冲突'):make_resolution(self.s,ref,self.official_ref,self.probes)

    def test_only_verified_alias_is_absorbed_and_other_identity_alerts_remain(self):
        before=self.pool.copy(deep=True)
        derived=canonical_pool(self.pool,self.resolution,self.ref)
        self.assertEqual(len(derived),len(self.pool)-20);self.assertNotIn(ALIAS,set(derived.stock_code))
        self.assertEqual(derived.stock_code.eq(OLD).sum(),20);self.assertFalse(derived.duplicated(['security_id','trade_date']).any())
        self.assertTrue(derived.loc[derived.stock_code.eq(OLD),'identity_source_symbols'].eq(OLD+'|'+ALIAS).all())
        pd.testing.assert_frame_equal(self.pool,before)
        warning=self.pool.copy();warning.loc[warning.stock_code.eq('000001.SZ'),'identity_warning']=True
        self.assertTrue(canonical_pool(warning,self.resolution,self.ref).loc[lambda f:f.stock_code.eq('000001.SZ'),'identity_warning'].all())

    def test_unresolved_and_wrong_month_still_stop_without_new_calls(self):
        resume_history(self.s,self.history,'month:2023-05')
        result=run_history(self.s,self.history,selected_jobs=['month:2023-05'],max_new_calls=32,authorize_new_requests=True,
            provider_factory=lambda:self.fail('cached unresolved pool cannot authenticate'))
        self.assertEqual(result['global_used'],self.before_calls);self.assertIn('confirmed_code_backfill',result['stopped_reason'])
        with self.assertRaises(ValueError):resume_history(self.s,self.history,'month:2023-06',identity_resolution=self.ref)

    def test_resume_reuses_canonical_prices_preserves_budget_and_publishes(self):
        original=within_root(self.s.warehouse,self.parent['source']['pool_path']);digest=sha256(original)
        resume_history(self.s,self.history,'month:2023-05',identity_resolution=self.ref)
        calls=len(self.provider.calls)
        result=run_history(self.s,self.history,selected_jobs=['month:2023-05'],max_new_calls=32,authorize_new_requests=True,
            provider_factory=lambda:self.provider)
        self.assertEqual(result['jobs']['month:2023-05']['state'],'COMPLETED')
        added=self.provider.calls[calls:]
        self.assertFalse(any(m in ('get_trade_list','get_trade_cal','get_st_list','get_suspended_list') for m,p in added))
        self.assertFalse(any(OLD in p.get('symbol',[]) for m,p in added))
        self.assertFalse(any(ALIAS in p.get('symbol',[]) for m,p in added))
        self.assertEqual(result['global_used'],self.before_calls+4)
        self.assertEqual(sha256(original),digest)
        selection=result['jobs']['month:2023-05']['payload'];price,pool=load_month_plan(self.s,within_root(self.s.warehouse,selection['price_plan']['path']))
        self.assertEqual(len(pool),80)
        from quant_core.cross_storage import read_core_reference
        tables,quality=read_core_reference(self.s,selection['core_reference'])
        self.assertTrue(quality['structural_pass']);self.assertEqual(len(tables['daily_prices']),80)
        self.assertEqual(tables['daily_prices'].security_id.nunique(),4)
        replay=run_history(self.s,self.history,selected_jobs=['month:2023-05'],max_new_calls=0,
            provider_factory=lambda:self.fail('completed month cannot authenticate'))
        self.assertEqual(replay['new_business_calls'],0)
        # 即使同时改文件哈希和计划计数，也不能借身份修复删去其他证券日。
        altered=copy.deepcopy(price);path=self.s.reports/'synthetic_missing_other_security.parquet'
        parquet_new(pool.iloc[1:].copy(),path)
        altered['source']['pool_path']=path.relative_to(self.s.warehouse).as_posix()
        altered['source']['pool_sha256']=sha256(path);altered['expected_security_days']-=1
        from quant_core.bulk_month import fingerprint
        altered['fingerprint']=fingerprint({k:v for k,v in altered.items() if k!='fingerprint'})
        invalid=immutable_report(self.s,'market_month_prices',altered)
        with self.assertRaisesRegex(ValueError,'派生身份池内容不符'):load_market_price_plan(self.s,invalid)

    def test_repair_reference_cannot_be_overwritten(self):
        resume_history(self.s,self.history,'month:2023-05',identity_resolution=self.ref)
        probes=copy.deepcopy(self.probes);r=probes[0];probes[0]=self.raw(r['method'],r['params'],self.provider.fetch(r['method'],r['params']))
        second=make_resolution(self.s,self.parent_ref,self.official_ref,probes)
        other=file_reference(self.s,immutable_report(self.s,'synthetic_identity_resolution',second))
        with self.assertRaisesRegex(ValueError,'不得覆盖'):resume_history(self.s,self.history,'month:2023-05',identity_resolution=other)
        with open_history(self.s,self.history) as store:
            self.assertEqual(store.jobs()['month:2023-05']['payload']['identity_resolution'],self.ref)
