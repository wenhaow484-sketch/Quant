"""100次独立预算、旧计划保护及生命周期互斥分类的离线回归。"""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

import test_bulk_month as fixtures
from quant_core.bulk_month import (MONTH_LIVE_CAMPAIGN, MonthProvider, fingerprint, load_month_plan,
    month_settings, save_month_plan, supersede_month_plan)
from quant_core.bulk_month_runner import run_month
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import month_core_root,publish_month_candidate,query_month_candidate
from quant_core.bulk_tasks import TaskStore
from quant_core.bulk_universe_review import review_status_matrices
from quant_core.lake import Lake,json_new,sha256


class CollectionBudgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.MonthTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f=self.fixture
        self.settings,self.pool,self.old=f.settings,f.pool,f.plan
        self.prior=save_month_plan(self.settings,self.old)
        self.prior_hash=sha256(self.prior)

    def derive(self, *, omitted=0, budget=100, facts=()):
        report={'period':'2023-06','source':self.old['source'],'expected_security_days':len(self.pool),
                'confirmed_omitted_security_days':omitted,'market_completeness_verified':False,'facts_used':list(facts)}
        path=self.settings.reports/('synthetic_pool_review_'+fingerprint(report)+'.json')
        if not path.exists():json_new(path,report)
        with patch('quant_core.bulk_month.load_month_plan',return_value=(self.old,self.pool)):
            return supersede_month_plan(self.settings,self.prior,path,budget=budget)

    def test_successor_is_new_campaign_and_never_rewrites_old_plan_or_state(self):
        run_month(self.settings,self.old,self.pool,max_new_calls=0)
        old_database=month_settings(self.settings).catalog
        old_hash=sha256(old_database)
        plan=self.derive()
        self.assertEqual(plan['campaign'],MONTH_LIVE_CAMPAIGN)
        self.assertEqual(plan['budget'],100)
        self.assertEqual(plan['tasks'],self.old['tasks'])
        self.assertEqual(plan['reuse'],self.old['reuse'])
        self.assertEqual(plan['supersedes']['sha256'],self.prior_hash)
        self.assertNotEqual(month_settings(self.settings,plan).catalog,old_database)
        result=run_month(self.settings,plan,self.pool,max_new_calls=0)
        self.assertEqual((result['budget'],result['used_business_calls']),(100,0))
        self.assertEqual(sha256(self.prior),self.prior_hash)
        self.assertEqual(sha256(old_database),old_hash)

    def test_total_and_per_run_budgets_are_independent_and_persist_after_resume(self):
        plan=self.derive()
        first_provider=fixtures.SyntheticProvider(self.pool)
        first=run_month(self.settings,plan,self.pool,max_new_calls=1,authorize_new_requests=True,provider_factory=lambda:first_provider)
        self.assertEqual((first['new_business_calls'],first['used_business_calls'],first['budget']),(1,1,100))
        second_provider=fixtures.SyntheticProvider(self.pool)
        second=run_month(self.settings,plan,self.pool,max_new_calls=3,authorize_new_requests=True,provider_factory=lambda:second_provider)
        self.assertIsNone(second['stopped_reason'])
        self.assertEqual((second['new_business_calls'],second['used_business_calls']),(3,4))
        again=run_month(self.settings,plan,self.pool,max_new_calls=0)
        self.assertEqual(again['used_business_calls'],4)
        self.assertEqual(again['new_business_calls'],0)

    def test_frozen_budget_metadata_cannot_change_in_place_but_new_plans_are_not_capped(self):
        plan=self.derive()
        run_month(self.settings,plan,self.pool,max_new_calls=0)
        with Lake(month_settings(self.settings,plan)) as lake:
            with self.assertRaises(ValueError):TaskStore(lake,campaign=plan['campaign'],budget=101)
        self.assertEqual(self.derive(budget=101)['budget'],101)
        self.assertEqual(self.derive(budget=3)['budget'],3)
        self.assertEqual(sha256(self.prior),self.prior_hash)

    def test_provider_removes_64_call_guard_and_needs_no_extra_authorization(self):
        plan=self.derive()
        provider=MonthProvider(self.settings,plan,remaining=100)
        self.assertIsNone(provider.max_calls)
        fake=fixtures.SyntheticProvider(self.pool)
        result=run_month(self.settings,plan,self.pool,max_new_calls=65,provider_factory=lambda:fake)
        self.assertEqual(result['new_business_calls'],4)

    def test_hundred_prior_attempts_are_kept_while_new_requests_continue(self):
        plan=self.derive()
        run_month(self.settings,plan,self.pool,max_new_calls=0)
        with Lake(month_settings(self.settings,plan)) as lake:
            task=plan['price_roots']['get_stock_daily'][0]
            for number in range(100):
                lake.con.execute("INSERT INTO api_attempts VALUES (?,?,?,NULL,NULL,NULL,'INTERRUPTED','synthetic',NULL)",
                                 [plan['campaign'],task,number+1])
        fake=fixtures.SyntheticProvider(self.pool)
        result=run_month(self.settings,plan,self.pool,max_new_calls=1,provider_factory=lambda:fake)
        self.assertEqual(result['used_business_calls'],101)
        self.assertEqual(result['stopped_reason'],'run_call_limit')

    def test_successor_plan_load_checks_parent_hash_and_original_four_caches(self):
        plan=self.derive()
        path=save_month_plan(self.settings,plan)
        f=self.fixture
        with patch('quant_core.bulk_month.query_bulk_pilot',return_value=self.pool),patch(
                'quant_core.bulk_month.read_cached_inputs',return_value=[(f.calendar_frame,f.calendar_meta)]):
            saved,_=load_month_plan(self.settings,path)
        self.assertEqual(saved['budget'],100)
        self.prior.write_text('{}',encoding='utf-8')
        with self.assertRaises(ValueError):load_month_plan(self.settings,path)

    def test_successor_publishes_in_its_own_core_and_catalog(self):
        plan=self.derive()
        provider=fixtures.SyntheticProvider(self.pool)
        run_month(self.settings,plan,self.pool,max_new_calls=12,authorize_new_requests=True,provider_factory=lambda:provider)
        tables,report=build_month_candidate(self.settings,plan,self.pool)
        self.assertEqual(report['budget'],100)
        self.assertTrue(report['structural_pass'])
        result=publish_month_candidate(self.settings,tables,report)
        self.assertFalse(result['research_ready'])
        self.assertFalse(month_core_root(self.settings).exists())
        answer=query_month_candidate(self.settings,'SELECT count(*) n FROM june_core.daily_prices',plan=plan)
        self.assertEqual(answer.iloc[0].n,len(self.pool))

    def test_confirmed_pool_omission_blocks_publication_even_with_complete_quotes(self):
        plan=self.derive(omitted=1)
        provider=fixtures.SyntheticProvider(self.pool)
        run_month(self.settings,plan,self.pool,max_new_calls=12,authorize_new_requests=True,provider_factory=lambda:provider)
        tables,report=build_month_candidate(self.settings,plan,self.pool)
        self.assertEqual(report['missing_key_counts'],{'plain':0,'post':0,'suspension':0,'st':0})
        self.assertFalse(report['structural_pass'])
        with self.assertRaises(ValueError):publish_month_candidate(self.settings,tables,report)
        self.assertFalse(month_core_root(self.settings,plan).exists())

    def test_review_delisting_evidence_marks_history_without_dropping_any_sample(self):
        code=self.pool.stock_code.iloc[0]
        plan=self.derive(facts=[{'stock_code':code,'kind':'delisted','date':'2023-07-01'}])
        provider=fixtures.SyntheticProvider(self.pool)
        run_month(self.settings,plan,self.pool,max_new_calls=12,authorize_new_requests=True,provider_factory=lambda:provider)
        tables,report=build_month_candidate(self.settings,plan,self.pool)
        self.assertTrue(report['structural_pass'])
        self.assertEqual(len(tables['universe']),len(self.pool))
        self.assertTrue(tables['status_daily'].loc[tables['status_daily'].stock_code.eq(code),'known_later_delisted'].all())
        self.assertEqual(report['known_lifecycle_conflict_keys'],[])

    def test_confirmed_lifecycle_conflict_blocks_otherwise_complete_publication(self):
        code=self.pool.stock_code.iloc[0]
        plan=self.derive(facts=[{'stock_code':code,'kind':'listed','date':'2024-01-01'}])
        provider=fixtures.SyntheticProvider(self.pool)
        run_month(self.settings,plan,self.pool,max_new_calls=12,authorize_new_requests=True,provider_factory=lambda:provider)
        tables,report=build_month_candidate(self.settings,plan,self.pool)
        self.assertFalse(report['structural_pass'])
        self.assertTrue(report['known_lifecycle_conflict_keys'])
        with self.assertRaises(ValueError):publish_month_candidate(self.settings,tables,report)


class UniverseDifferenceTests(unittest.TestCase):
    def matrices(self):
        dates=pd.to_datetime(['20230601','20230602'])
        pool=pd.DataFrame({'stock_code':['000001.SZ']*2,'trade_date':dates})
        rows=[(s,d,False,False) for s in ('000001.SZ','000002.SZ','000003.SZ','000004.SZ','689009.SH') for d in dates]
        frame=pd.DataFrame(rows,columns=['symbol','date','is_suspended','is_st'])
        frame['date']=frame.date.dt.strftime('%Y%m%d')
        return pool,frame

    def fact(self,code,kind,**kwargs):
        return {'stock_code':code,'kind':kind,'evidence_id':'synthetic-'+kind,'source_url':'https://example.invalid/evidence'}|kwargs

    def test_rectangular_false_matrix_does_not_mean_historical_listing(self):
        pool,frame=self.matrices()
        extra,report=review_status_matrices(pool,frame,frame,[])
        self.assertTrue(report['matrices']['st']['rectangular_matrix'])
        self.assertEqual(report['categories']['UNKNOWN']['security_days'],6)
        self.assertEqual(report['categories']['OUTSIDE_STRATEGY']['security_days'],2)
        self.assertEqual(report['confirmed_omitted_security_days'],0)

    def test_lifecycle_boundaries_identity_precedence_and_categories_are_mutually_exclusive(self):
        pool,frame=self.matrices()
        facts=[self.fact('000002.SZ','listed',date='2023-06-02'),
               self.fact('000002.SZ','active_interval',start='2023-06-02',end='2023-06-02'),
               self.fact('000003.SZ','delisted',date='2023-06-02'),
               self.fact('000004.SZ','code_retired',date='2020-01-01'),
               self.fact('000004.SZ','delisted',date='2020-01-01')]
        extra,report=review_status_matrices(pool,frame,frame,facts)
        counts={k:v['security_days'] for k,v in report['categories'].items()}
        self.assertEqual(counts,{'BEFORE_LISTING':1,'AFTER_DELISTING':1,'IDENTITY_CONFLICT':2,
                                 'OUTSIDE_STRATEGY':2,'CONFIRMED_POOL_OMISSION':1,'UNKNOWN':1})
        self.assertEqual(sum(counts.values()),len(extra))

    def test_true_status_alone_still_does_not_prove_listing(self):
        pool,frame=self.matrices()
        frame.loc[frame.symbol.eq('000002.SZ'),'is_suspended']=True
        frame.loc[frame.symbol.eq('000002.SZ'),'is_st']=True
        _,report=review_status_matrices(pool,frame,frame,[])
        self.assertEqual(report['confirmed_omitted_security_days'],0)
        self.assertEqual(report['matrices']['suspended']['extra_true'],2)

    def test_duplicate_and_inconsistent_matrix_keys_are_rejected(self):
        pool,frame=self.matrices()
        with self.assertRaises(ValueError):review_status_matrices(pool,pd.concat([frame,frame.iloc[:1]]),frame,[])
        with self.assertRaises(ValueError):review_status_matrices(pool,frame,frame.iloc[:-1],[])

    def test_market_mode_keeps_outside_false_only_rows_unknown_without_expanding_pool(self):
        pool,frame=self.matrices();suspended=frame.loc[~frame.symbol.eq('000002.SZ')].copy()
        extra,report=review_status_matrices(pool,suspended,frame,[],allow_outside_key_differences=True)
        self.assertFalse(report['identical_state_keys'])
        self.assertEqual(report['expected_security_days'],len(pool));self.assertEqual(report['confirmed_omitted_security_days'],0)
        self.assertEqual(report['state_key_difference']['st_only_keys'],2)
        unknown=extra.loc[extra.stock_code.eq('000002.SZ')]
        self.assertTrue(unknown.is_suspended.isna().all());self.assertTrue(unknown.is_st.eq(False).all())
        self.assertTrue(unknown.category.eq('UNKNOWN').all())

    def test_market_mode_never_waives_missing_candidate_status_or_duplicate_keys(self):
        pool,frame=self.matrices();missing=frame.loc[~(frame.symbol.eq('000001.SZ')&frame.date.eq('20230601'))]
        for s,t in ((missing,frame),(frame,missing),(missing,missing)):
            with self.subTest(rows=(len(s),len(t))):
                with self.assertRaisesRegex(ValueError,'候选键'):review_status_matrices(pool,s,t,[],allow_outside_key_differences=True)
        with self.assertRaises(ValueError):review_status_matrices(pool,pd.concat([frame,frame.iloc[:1]]),frame,[],allow_outside_key_differences=True)

    def test_one_sided_true_does_not_prove_listing_and_official_omissions_still_surface(self):
        pool,frame=self.matrices();suspended=frame.loc[~frame.symbol.eq('000002.SZ')].copy()
        st=frame.copy();st.loc[st.symbol.eq('000002.SZ'),'is_st']=True
        _,report=review_status_matrices(pool,suspended,st,[],allow_outside_key_differences=True)
        self.assertEqual(report['confirmed_omitted_security_days'],0)
        facts=[self.fact('000002.SZ','active_interval',start='2023-06-01',end='2023-06-02')]
        _,report=review_status_matrices(pool,suspended,st,facts,allow_outside_key_differences=True)
        self.assertEqual(report['confirmed_omitted_security_days'],2)


if __name__=='__main__':unittest.main()
