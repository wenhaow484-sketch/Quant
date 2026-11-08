"""独立年龄政策只用合成会计数据与合成候选。真实冻结复现另由运行清单验收。"""
from datetime import date,timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from test_csmar_indicators import issuer
from test_csmar_indicator_history import correction,stamp
from quant_core.csmar_age_models import attach,exact_a
from quant_core.csmar_age_panel import four_states,month,PROTOCOL
from quant_core.csmar_age_quality import lineage,side_views
from quant_core.csmar_age_read import summary
from quant_core.csmar_age_results import day_blocks,group_frame
from quant_core.csmar_financial import read
from quant_core.csmar_indicator_history import POLICY,evaluate,available_boundaries
from quant_core.lake import json_new,parquet_new,sha256
from quant_core.market_month import file_reference

REG=read(PROTOCOL)
SPECS={s['id'].split('.')[-1]:s for s in read(POLICY)['candidates'] if s['id'] in REG['indicators']}
P=date(2023,3,31)
LEV='F011201A'; ROA='F050204C';GROW='F081603B';CASH='F060101B'


def fixture(age):
    i=issuer()
    i.lib.policy=dict(i.lib.policy,max_quarter_age_days=age)
    for key in ('FI_T5','FI_T6','FI_T8','FS_Comscfd'):
        i.lib.trusted[key]=True
    for p in list(i.public):
        row=dict(src_member='synthetic',src_start=10,Source='0',Typrep='A')
        i.data['FI_T5'][p]=[row|{ROA:'0.306667' if p==P else None}]
        i.data['FI_T8'][p]=[row|{GROW:'0' if p==P else None}]
        i.data['FI_T6'][p]=[row|{CASH:'0.5' if p==P else None}]
        t,code,_=i.lib.policy['terms']['ocf']
        i.lib.trusted[t]=True
        i.data[t][p]=[row|{code:'6','IfCorrect':'0','DeclareDate':None}]
        i.data['FS_Comins'][p][0]['B001101000']='200'
    return i


def val(i,key,age):
    return evaluate(i,SPECS[key],stamp(str(P+timedelta(days=age))))


class AgeSemantics(unittest.TestCase):
    def test_inclusive_boundaries_and_independent_policies(self):
        old,new=fixture(200),fixture(250)
        for day in (200,201,250,251):
            for i,cap in ((old,200),(new,250)):
                f=val(i,LEV,day)
                self.assertEqual(f['age_days'],day)
                self.assertEqual(f.get('reason'),'stale_report' if day>cap else None)
                self.assertEqual(f.get('value'),.5 if day<=cap else None)

    def test_leap_calendar_weekend_and_local_midnight(self):
        self.assertEqual((date(2024,4,30)-date(2023,9,30)).days,213)
        self.assertEqual((date(2026,4,30)-date(2025,9,30)).days,212)
        i=fixture(250)
        first=i.public[P][0]
        local=pd.Timestamp(first,tz='Asia/Shanghai')+pd.Timedelta(days=1)
        self.assertNotEqual(evaluate(i,SPECS[LEV],local-pd.Timedelta(seconds=1)).get('period'),str(P))
        self.assertEqual(evaluate(i,SPECS[LEV],local)['period'],str(P))
        # 原信号时钟遗漏周末或假期，边界投影到下一条实际信号。
        clock=[P+timedelta(days=n) for n in [200,202,250,254]]
        self.assertIn(clock[1],available_boundaries(i,clock,clock[0],clock[-1],200))
        self.assertIn(clock[-1],available_boundaries(i,clock,clock[0],clock[-1],250))

    def test_correction_inside_extension_no_age_reset_and_no_future(self):
        i=fixture(250)
        before=val(i,ROA,205)
        target=P+timedelta(days=220)
        first=i.public[P][0]
        i.data['FS_Comins'][P][0].update(B002000000='18',IfCorrect='1',DeclareDate=str(target))
        i.events[P]=[correction('profit',first,target,'12','18')]
        i.data['FI_T5'][P][0][ROA]='0.326667'
        i.facts.clear()
        for age in (205,220):
            self.assertAlmostEqual(val(i,ROA,age)['value'],before['value'],places=6)
        changed=val(i,ROA,221)
        self.assertEqual((changed['period'],changed['age_days'],changed['last_public_day']),(str(P),221,str(target)))
        self.assertAlmostEqual(changed['value'],.326667,places=6)
        self.assertEqual(val(i,ROA,251)['reason'],'stale_report')

    def test_new_report_no_fallback_and_history_older_than_cap(self):
        i=fixture(250)
        for key in (ROA,GROW):
            f=val(i,key,230)
            self.assertIsNotNone(f.get('value'),f)
            self.assertGreater((P+timedelta(days=230)-date(2022,3,31)).days,250)
        p=date(2023,6,30)
        i.data['IAR_Rept'][p]=[dict(src_member='S',src_start=1,Sctcd='2',Reptyp='2',Annodt='2023-10-31')]
        i.index_dates();i.latest.clear()
        f=evaluate(i,SPECS[LEV],stamp('2023-11-01'))
        self.assertEqual(f['period'],str(p))
        self.assertIsNone(f.get('value'))

    def test_stale_reveals_other_failures(self):
        for kind in ('missing','conflict','denominator'):
            for cap in (200,250):
                i=fixture(cap)
                if kind=='denominator':
                    i.data['FS_Comins'][P][0]['B002000000']='-12'
                    i.data['FI_T6'][P][0][CASH]=None
                elif kind=='conflict':
                    i.data['FI_T6'][P].append(dict(i.data['FI_T6'][P][0]))
                else:
                    i.data['FS_Comins'][P][0]['B002000000']=None
                f=val(i,CASH,210)
                self.assertIsNone(f.get('value'))
                self.assertEqual(f['reason']=='stale_report',cap==200)
                if kind=='denominator' and cap==250:
                    self.assertIn('denominator',f['reason'])

    def test_event_expansion_age_increments_and_four_only(self):
        clock=[P+timedelta(days=n) for n in (199,200,201,220,250,251,252)]
        for cap in [200,250]:
            i=fixture(cap)
            rows,_,_=four_states(i,'issuer',clock,(clock[0],clock[-1]),list(SPECS.values()),cap)
            expected=[val(fixture(cap),LEV,(d-P).days).get('value') for d in clock]
            with tempfile.TemporaryDirectory() as tmp,duckdb.connect() as c:
                c.execute("SET TimeZone='Asia/Shanghai'")
                c.register('age_states',pd.DataFrame(rows))
                keys=pd.DataFrame(dict(trade_date=pd.to_datetime(clock),security_id='issuer',stock_code='test',
                    feature_available_at=[stamp(str(d)) for d in clock],earliest_decision_at=[stamp(str(d))+pd.Timedelta(days=1) for d in clock],
                    stage='train',price_volume_valid=True))
                inp=Path(tmp)/'in.parquet';out=Path(tmp)/'out.parquet'
                parquet_new(keys,inp)
                month(c,str(inp),list(SPECS),out)
                result=c.read_parquet(str(out)).df()
                self.assertEqual(result.report_age_days.tolist(),[199,200,201,220,250,251,252])
                self.assertEqual(result[LEV].notna().tolist(),[v is not None for v in expected])
                self.assertNotIn('F053301B',result)
        self.assertEqual(sha256(POLICY),REG['parent_protocol_sha256'])
        self.assertEqual(read(POLICY)['max_quarter_age_days'],200)


class Pairing(unittest.TestCase):
    def test_equal_amount_but_replaced_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            requests=pd.DataFrame(dict(security_id=['id'],indicator=[LEV],report_period=[P],asof_day=[P+timedelta(days=200)]))
            term=pd.DataFrame(dict(security_id='id',period=P,term=['assets','liabilities'],first_used=P,detail=['asset version','debt version']))
            native=pd.DataFrame(dict(security_id=['id'],period=[P],table_name=['FI_T1'],member=['filing'],offset=[17]))
            for k,v in [('terms',term),('native',native),('altered',term.assign(detail='other version'))]:
                parquet_new(v,folder/(k+'.parquet'))
            data={k:[str(folder/(k+'.parquet'))] for k in ('terms','native')}
            for changed in (False,True):
                with duckdb.connect() as c:
                    c.register('common',requests)
                    if changed:
                        with self.assertRaisesRegex(ValueError,'来源版本'):
                            lineage(c,data,data|{'terms':[str(folder/'altered.parquet')]},[LEV])
                    else:
                        self.assertEqual(lineage(c,data,data,[LEV]),dict(requests=2,anchors=1))

    def test_exact_baseline_gate_detects_changed_account_row(self):
        with tempfile.TemporaryDirectory() as tmp,duckdb.connect() as c:
            a,b=(Path(tmp)/(s+'.parquet') for s in ('a','b'))
            parquet_new(pd.DataFrame({'phase':[0,1],'equity':[100.,90.]}),a)
            parquet_new(pd.DataFrame({'phase':[0,1],'equity':[100.,91.]}),b)
            old=dict.fromkeys(('model_sha256','training_matrix_sha256','sample_counts','sample_hashes','prediction_rows','backtest_dates'),'fixture')
            old.update(outputs={'nav.parquet':a},validation=dict(m0_original_model_scores_evaluation_exact=True,m0_corrected_c_financial_match=True))
            reader=SimpleNamespace(file=lambda r:r)
            exact_a(c,reader,old,old)
            with self.assertRaisesRegex(ValueError,'账户'):
                exact_a(c,reader,old|{'outputs':{'nav.parquet':b}},old)

    def test_read_only_projection_rejects_changed_quality_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);settings=SimpleNamespace(warehouse=root,data_root=root)
            def ref(name):
                return file_reference(settings,root/name)
            json_new(root/'reg.json',dict(dependencies={'protocol':sha256(PROTOCOL)},protocol=REG))
            df=pd.DataFrame(dict(pool=['all_frozen','price_volume_valid'],axis='stage',indicator='all_four',period='train',n=[4,3]))
            parquet_new(df,root/'coverage.parquet')
            panel={'path':'panel.json','sha256':'a'*64}
            json_new(root/'q.json',dict(dependencies=dict(registration=ref('reg.json'),panel=panel),outputs={'coverage':ref('coverage.parquet')}))
            release=root/'release.json'
            json_new(release,dict(scope='exploratory_historical_reconstruction',status='complete',registration=ref('reg.json'),quality=ref('q.json'),panel=panel))
            with patch('quant_core.csmar_age_read.RELEASE',release):
                self.assertEqual(summary(settings,'coverage',pool='price_volume_valid')[1].n.tolist(),[3])
                with self.assertRaises(ValueError):
                    summary(settings,'not_registered')
                with (root/'coverage.parquet').open('ab') as f:
                    f.write(b'tampered fixture')
                with self.assertRaises(ValueError):
                    summary(settings,'coverage')

    def test_nan_numeric_dense_flags_and_order(self):
        day=pd.Timestamp('2024-04-19')
        ts=stamp(str(day.date()))
        base=pd.DataFrame(dict(trade_date=day,stock_code=['z','b'],security_id=['s2','s1'],stage='train',
                               feature_available_at=ts,earliest_decision_at=ts+pd.Timedelta(days=2),scorable=True))
        finance=base.drop(columns='scorable').loc[::-1].assign(price_volume_valid=True)
        finance[LEV]=[.2,np.nan]
        result=attach(base,finance,[LEV],flags=True)
        self.assertEqual(result.security_id.tolist(),['s2','s1'])
        self.assertTrue(np.isnan(result[LEV].iloc[0]))
        self.assertEqual(result[LEV+'_available'].tolist(),[0,1])
        with self.assertRaises(ValueError):
            attach(base,finance.iloc[:1],[LEV],flags=True)
        with self.assertRaises(ValueError):
            attach(base,finance.assign(stage='validation'),[LEV],flags=False)
        with self.assertRaises(ValueError):
            attach(base,finance.assign(**{LEV+'_available':1}),[LEV],flags=True)

    def test_common_value_source_and_recovery_mismatch_rejected(self):
        days=[P+timedelta(days=k) for k in (200,201)]
        with tempfile.TemporaryDirectory() as tmp,duckdb.connect() as c:
            c.execute("SET TimeZone='Asia/Shanghai'")
            base=pd.DataFrame(dict(stock_code='test',security_id='id',trade_date=days,
                feature_available_at=[stamp(str(d)) for d in days],earliest_decision_at=[stamp(str(d))+pd.Timedelta(days=1) for d in days],
                stage='train',price_volume_valid=True,state_day=days))
            old=base.assign(**{LEV:[.5,None]})
            old_states=pd.DataFrame(dict(security_id='id',starts=days,period=P,first_disclosure=date(2023,4,20)))
            old_states[LEV+'_day']=['2023-04-20',None]
            old_states[LEV+'_status']=['direct','stale_report']
            c.register('old_states',old_states)
            new=base.assign(report_period=P,first_disclosure=date(2023,4,20),report_age_days=[200,201],
                             **{LEV:.5,LEV+'_available':1,LEV+'_day':'2023-04-20',LEV+'_status':'direct'})
            source=Path(tmp)/'old.parquet';parquet_new(old,source)
            for n,other in enumerate((new,new.assign(**{LEV:.4}),new.assign(**{LEV+'_day':'2023-05-01'}),
                                      new.assign(report_age_days=[200,190]))):
                dest=Path(tmp)/f'new{n}.parquet';parquet_new(other,dest)
                if n:
                    with self.assertRaises(ValueError):
                        side_views(c,source,dest,[LEV])
                else:
                    side_views(c,source,dest,[LEV])

    def test_auxiliary_groups_are_disjoint_and_intervals_are_bounded(self):
        sample=pd.DataFrame(dict(stage='diagnostic',trade_date=pd.Timestamp('2024-04-01'),mask200=[15,0,2,1],
            mask250=[15,15,2,3],observed=[True,False,True,True],label_open_post_20=[1,None,1,2],A=[1,2,3,4]))
        df=group_frame(sample,['A']).set_index('group')
        self.assertEqual(df.loc['became_complete','candidates'],1)
        self.assertEqual(df.loc[['both_complete','restored_at_least_one','other_incomplete'],'candidates'].sum(),4)
        daily=pd.DataFrame(dict(stage='diagnostic',trade_date=pd.date_range('2024-04-01',periods=8),candidates=4,
                                labels_observed=3,decision_year=2024,rank_ic=.1))
        stats=day_blocks(daily,['rank_ic'],REG['evaluation']['uncertainty'])
        self.assertTrue(stats.lo21.isna().all())
        self.assertTrue(stats.observed.eq(24).all())
