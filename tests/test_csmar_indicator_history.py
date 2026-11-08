"""首批v2。仅合成财务数据、时钟、诊断分母及不可变分区。"""
from datetime import date,timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from test_csmar_indicators import issuer
from quant_core.bulk_month import fingerprint
from quant_core.csmar_diagnostic_inputs import accepted_calendar
from quant_core.csmar_financial import read
from quant_core.csmar_indicator_history import GROSS,POLICY,checkpoint,evaluate,issuer_states,materialize_month
from quant_core.csmar_indicator_pit import Unavailable,compute,dependencies
from quant_core.csmar_indicator_quality import coverage,pair_day,reason_type
from quant_core.csmar_indicator_study import block_mean,diagnostic_day
from quant_core.lake import parquet_new,sha256
from quant_core.replay_inputs import FrozenReader

POL=read(POLICY)
SPECS={s['id'].split('.')[-1]:s for s in POL['candidates']}
P=date(2023,3,31)


def stamp(s):
    return pd.Timestamp(s+'T15:01:00+08:00')


def gross_issuer(revenue,margin):
    i=issuer()
    i.lib.trusted['FI_T5']=True
    for period,rows in i.data['FS_Comins'].items():
        rows[0].update(B001101000=str(revenue),B001201000='4')
        i.data['FI_T5'][period]=[dict(Source='0',Typrep='A',src_member='fixture-fi',src_start=2,F053301B=margin)]
    return i


def correction(term,report,day,before,after):
    code,name={'revenue':('B001101000','营业收入'),'cost':('B001201000','营业成本'),
               'profit':('B002000000','净利润')}[term]
    return dict(state_role='A',ReportObject='2',AccountingSubjectCode=code,AccountingSubject=name,
                CorrectionDescription='1',SubjectType='1',link_status='matched_id',amount_status='exact',
                original_notice_day=report,event_day=day,before_yuan=before,after_yuan=after,
                src_member='synthetic-change',src_start=7)


class FinancialBoundaries(unittest.TestCase):
    def test_only_positive_revenue_and_legacy_preserved(self):
        for revenue,margin,expected in [(10,'0.6',0.6),(0,None,None),(-10,None,None)]:
            fact=evaluate(gross_issuer(revenue,margin),SPECS[GROSS],stamp('2023-05-01'))
            self.assertEqual(fact.get('value'),expected)
            if expected is None:
                self.assertEqual(fact['reason'],'zero_or_disallowed_negative_denominator')
        old=read(POLICY.with_name('csmar_indicator_candidates_v1.json'))
        orig=next(s for s in old['candidates'] if s['id'].endswith(GROSS))
        self.assertEqual(compute(orig,P,[Decimal('-10'),Decimal('4')]),Decimal('1.4'))
        self.assertEqual(len(SPECS),18)
        self.assertEqual(sum(s['role']=='primary' for s in SPECS.values()),4)
        self.assertTrue(set(POL['excluded']['cumulative_flow_over_stock']).isdisjoint(SPECS))

    def test_negative_to_positive_dated_reconstruction_and_append(self):
        i=gross_issuer(-10,None)
        spec=SPECS[GROSS]
        before=evaluate(i,spec,stamp('2023-05-31'))
        i.data['FS_Comins'][P][0].update(IfCorrect='1',DeclareDate='2023-06-01',B001101000='10')
        i.data['FI_T5'][P][0]['F053301B']='0.6'
        event_day=date(2023,6,1)
        i.events[P]=[correction(k,date(2023,4,20),event_day,b,a)
                     for k,b,a in [('revenue','-10','10'),('cost','4','4')]]
        i.facts.clear()
        for d in ('2023-05-31','2023-06-01'):
            self.assertEqual(evaluate(i,spec,stamp(d)).get('reason'),before['reason'])
        after=evaluate(i,spec,stamp('2023-06-02'))
        self.assertEqual((after['value'],after['period'],after['last_public_day']),(0.6,str(P),'2023-06-01'))
        i.events[P].append(i.events[P][0])
        i.facts.clear()
        self.assertEqual(reason_type(evaluate(i,spec,stamp('2023-06-03'))['reason']),'retrospective_evidence_hold')

    def test_ttm_duration_mean_scope_and_prior_correction(self):
        spec=SPECS['F050504C']
        self.assertEqual([p for _,p in dependencies(spec,P)],[P,date(2022,12,31),date(2022,3,31),P,date(2022,3,31)])
        self.assertEqual(compute(spec,P,[12,100,20,200,300]),92/250)
        self.assertEqual(compute(spec,date(2022,12,31),[100,200,300]),100/250)
        i=gross_issuer(10,'0.6')
        prev=date(2022,12,31)
        i.data['FS_Comins'][prev][0].update(IfCorrect='1',DeclareDate='2023-06-01',B002000000='90')
        i.events[prev]=[correction('profit',date(2023,3,20),date(2023,6,1),'100','90')]
        i.data['FI_T9'][P][0]['F090101C']='0.82'
        clock=[date(2023,5,31)+timedelta(days=j) for j in range(4)]
        states,ledger,_=issuer_states(i,'issuer',clock,(clock[0],clock[-1]),[SPECS['F090101C'],SPECS[GROSS]],200)
        self.assertEqual([(r['starts'],r['period'],r['F090101C']) for r in states],
                         [(clock[0],str(P),.92),(clock[2],str(P),.82)])
        self.assertTrue(any(r[1:4]==(prev,'profit',clock[2]) for r in ledger))

    def test_ipo_actual_date_staleness_and_uncertain_identity(self):
        i=gross_issuer(10,'0.6')
        self.assertNotEqual(evaluate(i,SPECS[GROSS],stamp('2023-04-20'))['period'],str(P))
        self.assertEqual(evaluate(i,SPECS[GROSS],stamp('2023-04-21'))['period'],str(P))
        i.data['FI_T1'][P][0]['Source']='1'
        i.facts.clear()
        self.assertIn('IPO',evaluate(i,SPECS[GROSS],stamp('2023-04-21'))['reason'])
        i.data['FI_T1'][P][0]['Source']='0'
        self.assertEqual(evaluate(i,SPECS[GROSS],stamp(str(P+timedelta(days=201))))['reason'],'stale_report')
        self.assertEqual(evaluate(i,SPECS[GROSS],stamp(str(P+timedelta(days=200))))['value'],.6)
        self.assertIn('identity',evaluate(None,SPECS[GROSS],stamp('2023-05-01'))['reason'])


class PublicationAndDiagnostics(unittest.TestCase):
    def test_missing_legacy_raw_requires_frozen_calendar_and_mart_window_hashes(self):
        days=['20230103','20230104','20230105']
        digest=fingerprint(days)
        item=dict(kind='legacy',method='get_trade_cal',path='legacy-day',sha256='original',
                  manifest='old-manifest',manifest_sha256='proof',
                  params=dict(exchange='SH',start_date='20230101',end_date='20230131'))
        snapshot=dict(acceptance='a',periods=['2023-01'],quality_references=['q'],calendar_references=[item],
                      calendar_sha256=digest)
        records={'a':{'pass':True,'monthly':{'2023-01':{'base_core':{'quality':'q'},
                     'daily_coverage':[{'trade_date':s} for s in days]}}},
                 'c':dict(status='complete',input_snapshot='snap',outputs={'frozen_inputs.json':'snap'}),
                 'snap':snapshot,'q':dict(period='2023-01',calendar_source={'reference':item}),
                 'm':dict(labels={'20':{}},period='2023-01',acceptance='a',calendar_hash=digest)}
        reader=SimpleNamespace(json=records.__getitem__)
        plan=SimpleNamespace(inputs={'acceptance':'a','corrected_comparison':'c'})
        with patch('quant_core.csmar_diagnostic_inputs.read_evidence',side_effect=FileNotFoundError):
            cal,record=accepted_calendar(None,reader,plan,{'2023-01':'m'})
            self.assertEqual((len(cal),record['verified_months']),(3,1))
            records['m']['calendar_hash']='wrong'
            with self.assertRaisesRegex(ValueError,'窗口'):
                accepted_calendar(None,reader,plan,{'2023-01':'m'})
            snapshot['calendar_sha256']='wrong'
            with self.assertRaisesRegex(ValueError,'哈希'):
                accepted_calendar(None,reader,plan,{'2023-01':'m'})

    def test_failure_resume_hash_and_legacy(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name).resolve()
            settings=SimpleNamespace(warehouse=root)
            dest=root/'part'
            def interrupted(loc):
                (loc/'partial').write_text('incomplete')
                raise RuntimeError('interrupted')
            def complete(loc):
                path=loc/'data'
                path.write_text('complete')
                return {'data':path},{'rows':1}
            with self.assertRaisesRegex(RuntimeError,'interrupted'):
                checkpoint(settings,FrozenReader(settings),dest,{'version':2},interrupted)
            self.assertFalse((dest/'manifest.json').exists())
            saved=checkpoint(settings,FrozenReader(settings),dest,{'version':2},complete)
            digest=sha256(dest/'manifest.json')
            self.assertEqual(checkpoint(settings,FrozenReader(settings),dest,{'version':2},interrupted),saved)
            with self.assertRaisesRegex(ValueError,'冲突'):
                checkpoint(settings,FrozenReader(settings),dest,{'version':3},complete)
            self.assertEqual(digest,sha256(dest/'manifest.json'))
            (root/saved['outputs']['data']['path']).write_text('changed')
            with self.assertRaisesRegex(ValueError,'哈希'):
                checkpoint(settings,FrozenReader(settings),dest,{'version':2},complete)

    def test_month_full_keys_and_future_state(self):
        with tempfile.TemporaryDirectory() as name,duckdb.connect() as con:
            root=Path(name)
            con.execute("SET TimeZone='Asia/Shanghai'")
            df=pd.DataFrame(dict(security_id=['x','y'],stock_code=['x','y'],trade_date=[date(2024,1,5)]*2,
                                 feature_available_at=[stamp('2024-01-05')]*2,earliest_decision_at=[stamp('2024-01-08')]*2,
                                 stage=['train']*2,price_volume_valid=[True,False]))
            states=pd.DataFrame(dict(security_id=['x','x','y'],starts=[date(2024,1,1),date(2024,1,8),date(2024,1,1)],
                                     F=[.5,2.,None]))
            parquet_new(df,root/'keys.parquet')
            parquet_new(states,root/'states.parquet')
            _,stats=materialize_month(con,root/'keys.parquet',[str(root/'states.parquet')],['F'],root/'out.parquet')
            self.assertEqual(stats['rows'],2)
            self.assertEqual(con.execute('SELECT security_id,F FROM panel_month ORDER BY 1').fetchall(),[('x',.5),('y',None)])

    def test_own_and_common_ties_maturity_pair_counts(self):
        n=30
        g=pd.DataFrame(dict(A=np.arange(n,dtype=float),B=[1.]*20+[None]*10,
                            observed=[True]*25+[False]*5,label_open_post_20=np.arange(n)*.01,
                            sample_reason=['supervised']*25+['immature_at_cutoff']*5))
        day=pd.Timestamp('2024-05-06')
        d,t=diagnostic_day(g,['A','B'],POL['evaluation'],day)
        own,constant,common,_=d
        self.assertEqual((own['base_candidates'],own['pairs'],own['immature'],common['pairs']),(30,25,5,20))
        self.assertAlmostEqual(own['ic'],1)
        self.assertTrue(pd.isna(constant['rank_ic']))
        self.assertEqual(sum(row['selected'] for row in t if row['scope']=='own' and row['factor_id']=='A'),30)
        self.assertEqual(pair_day(g,['A','B'],[(0,1)],20)[0][2],20)

    def test_coverage_includes_null_statuses_and_deduplicates_disclosures(self):
        day=date(2024,5,6)
        with tempfile.TemporaryDirectory() as name,duckdb.connect() as con:
            root=Path(name)
            live='direct_supplier_no_observed_revision'
            states=pd.DataFrame(dict(security_id=['x','y'],starts=[day]*2,period=['2024-03-31']*2,
                first_disclosure=['2024-04-25']*2,F053301B=[.3,None],F053301B_status=[live,'missing_final_value'],
                F053301B_day=['2024-04-25',None],gross_v1=[.3,None],gross_v1_status=[live,'missing_final_value']))
            panel=pd.DataFrame(dict(security_id=['x','x','y'],state_day=[day]*3,
                trade_date=[day,day+timedelta(days=1),day],stage=['train']*3,price_volume_valid=[True,True,False],
                F053301B=[.3,.3,None]))
            parquet_new(states,root/'states.parquet')
            parquet_new(panel,root/'panel.parquet')
            files=coverage(con,{'2024-05':str(root/'panel.parquet')},{'states':[str(root/'states.parquet')]},
                           [GROSS],[GROSS],root)
            self.assertEqual(con.execute("SELECT candidates,valid,report_disclosures FROM read_parquet(?) WHERE month='all'",
                                         [str(files['coverage'])]).fetchall(),[(3,2,1)])
            self.assertEqual(con.execute("SELECT security_days FROM read_parquet(?) WHERE month='all' AND status='missing_final_value'",
                                         [str(files['reasons'])]).fetchall(),[(1,)])

    def test_time_block_matches_explicit_overlapping_draws(self):
        x=np.linspace(-1,1,58)
        x[7:16]=np.nan
        w,reps,seed=21,80,10
        starts=np.random.default_rng(seed).integers(0,len(x)-w+1,(reps,3))
        idx=(starts[...,None]+np.arange(w)).reshape(reps,-1)[:,:len(x)]
        np.testing.assert_allclose(block_mean(x,w,reps,seed),np.quantile(np.nanmean(x[idx],axis=1),[.025,.975]))
        self.assertEqual(block_mean([1]*4,w,reps,seed),[None,None])
