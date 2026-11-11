from datetime import date,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from quant_core.lake import parquet_new
from quant_core.style_cap_diagnostics import measure_day
from quant_core.style_cap_financial import AMOUNTS,FI,bind_financial
from quant_core.style_cap_panel import one_month,read_direct
from quant_core.style_cap_results import monthly_coverage


class DirectMarketCapTests(unittest.TestCase):
    def test_displayed_components_challenge_and_two_scopes(self):
        rows=[]
        for symbol,other in [('000001',None),('000002',20),('000003',None),('000004',None),('000005',None),('000006',None)]:
            for scope in ('A','B'):
                if symbol=='000004' and scope=='B': continue
                common=100 if scope=='A' else 60
                row={k:None for k in AMOUNTS}
                row.update(Stkcd=symbol,Accper='2023-06-30',Typrep=scope,IfCorrect='0',DeclareDate='',
                           src_member='synthetic',src_start=2,A003101000='40',A003102000='20',
                           A003105000=str(common-60),A003103000='0',A003102101='0',A003111000='0',
                           A003112000=str(other) if other else None,A003200000='0',A002000000='300',
                           A003000000=str(common+(other or 0)),A003100000=str(common+(other or 0)),
                           A001000000=str(common+(other or 0)+300))
                if symbol=='000003' and scope=='B':row['A003112101']='5'
                if symbol=='000005':row['IfCorrect']='1'
                rows.append(row)
                if symbol=='000006' and scope=='B': rows.append(row.copy())
        with duckdb.connect() as con:
            con.register('FS_Combas',pd.DataFrame(rows))
            con.register('FI_T10',pd.DataFrame([dict(Stkcd='000001',Accper='2023-06-30',Source='0',src_member='m',src_start=1,
                                                    **dict.fromkeys(FI,'1'))]))
            con.execute('CREATE TABLE event_rows(security_id VARCHAR,stated_period DATE,ReportObject VARCHAR,state_role VARCHAR)')
            bind_financial(con)
            x=con.execute('SELECT symbol,inferred FROM financial_scope ORDER BY symbol').fetchall()
            self.assertTrue(x[0][1])
            self.assertFalse(any(value for _,value in x[1:]))
            self.assertEqual(con.execute("SELECT conflicting_parent_row FROM financial_scope WHERE symbol='000006'").fetchall(),[(True,)])
            self.assertEqual(con.execute('SELECT count(*) FROM checked_statements WHERE reconciled AND instruments<>0').fetchall()[0][0],0)

    def test_zero_denominator_and_gross_additions_exits(self):
        base=dict(pool='price_volume',denominator=4,size_v1=2,size_v2=2,size_added=1,size_exited=1,
                  bp_v1=0,bp_v2=1,bp_added=1,bp_exited=0)
        daily=pd.DataFrame([dict(base,trade_date=pd.Timestamp('2023-04-01')),
            dict({k:(0 if isinstance(v,int) else v) for k,v in base.items()},trade_date=pd.Timestamp('2023-05-01'))])
        result=monthly_coverage(daily).set_index(['month','feature'])
        self.assertEqual(result.loc[('2023-04','size'),'exited'],1)
        self.assertEqual(result.loc[('2023-04','bp'),'v2_rate'],0.25)
        self.assertTrue(pd.isna(result.loc[('2023-05','bp'),'v2_rate']))

    def test_request_grain_and_source_quarantine(self):
        with TemporaryDirectory() as tmp, duckdb.connect() as con:
            path=Path(tmp)/'raw.parquet'
            parquet_new(pd.DataFrame(dict(symbol=['000001.SZ']*2,date=['20230201']*2,market_cap=[100,111])),path)
            params=dict(symbol=['000001.SZ'],start_date='2023-02-01',end_date='2023-02-02')
            meta=dict(request_key='key',params=params,method='get_factor',frame=dict(rows=2),parquet_path=str(path),parquet_sha256='h')
            reader=SimpleNamespace(json=lambda _:meta,file=lambda ref:ref['path'])
            rec=dict(request_key='key',manifest_path='x',manifest_sha256='m',batch_id='b')
            with self.assertRaisesRegex(ValueError,'duplicate'):
                read_direct(con,reader,[dict(task={'params':params},record=rec,rows=2)])

    def test_pairwise_population_precedes_label_and_100_name_gate(self):
        d=pd.Timestamp('2021-09-01')
        p=pd.DataFrame(dict(trade_date=d,observed=[True]*95+[False]*6,sample_reason=['supervised']*101,
                       label_open_post_20=np.arange(101),size=np.arange(101),bp=np.arange(101,dtype=float)))
        p.loc[0,'bp']=np.nan
        policy=dict(groups=5,min_pairs=20,minimum=100)
        pair,scores,buckets=measure_day(p,'validation',d,policy)
        self.assertEqual(pair['pairs'],100)
        self.assertAlmostEqual(pair['correlation'],1)
        self.assertEqual(next(v for v in scores if v['scope']=='common' and v['factor_id']=='bp')['pairs'],94)
        self.assertEqual(sum(v['selected'] for v in buckets if v['scope']=='common' and v['factor_id']=='bp'),100)
        p.loc[1,'bp']=np.nan
        pair,scores,_=measure_day(p,'validation',d,policy)
        self.assertTrue(np.isnan(pair['correlation']))
        self.assertTrue(all(np.isnan(v['rank_ic']) for v in scores if v['scope']=='common'))

    def test_daily_join_clock_cross_class_missingness_and_fallback(self):
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            qdate=date(2022,6,30)
            records=[]
            for i,(code,age,total,a,volume) in enumerate([
                  ('000888.SZ',250,10,10,10),('000888.SZ',251,10,10,10),('600030.SH',250,15,10,10),
                  ('000006.SZ',250,10,10,10),('000009.SZ',250,10,10,0),('000011.SZ',250,15,15,10)]):
                day=qdate+timedelta(days=age)
                known=not code.startswith('000006')
                records.append(dict(stock_code=code,security_id=code,trade_date=day,state_day=day,
                    feature_available_at=pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1),
                    earliest_decision_at=pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(days=1),price_volume_valid=True,
                    stage='train',kind='general_only',report_period=qdate,report_age_days=age,
                    first_disclosure=date(2022,8,1) if known else None,leverage_reason='ok',source_sha=None,
                    share_public_day=None,total_a_shares=a,total_shares=total,preferred_shares=0,
                    parent_equity=80,other_equity=5,plain_close=10,size=np.log(100) if total!=a else None,
                    bp=None,m_a=100 if total!=a else None,m_q=None,book_common=None,vol=volume))
            base=pd.DataFrame(records).sort_values(['trade_date','stock_code','security_id'])
            prices=base[['stock_code','trade_date','plain_close','vol']].rename(columns={'vol':'volume_shares','plain_close':'close'})
            prices=prices.assign(price_adjustment='pandadata_daily_unadjusted_candidate',raw_batch_id='price')
            books=base[['security_id','stock_code','state_day','kind']].copy().assign(signed_common=75,book_path='reported_nonordinary_amount',
                        parent_day=qdate,instrument_day=qdate,stated_preferred=False)
            for k in ('parent_reason','instrument_reason','a_member','a_offset','b_member','b_offset','parent_member','parent_offset',
                      'instrument_member','instrument_offset','filing_sha','filing_day','previous_dual_period','previous_dual_day'):
                books[k]=None
            regimes=pd.DataFrame([dict(symbol=s[:6],basis_day=qdate,usable_day=qdate,public_day=qdate,anchor_shares=10,
                     preferred_flag=False,source='quarter',member='m',row_offset=1) for s in base.stock_code.unique()])
            for k,df in [('base',base),('prices',prices),('books',books),('regimes',regimes)]:
                parquet_new(df,folder/(k+'.parquet'))
            reader=SimpleNamespace(file=lambda v:v,partition=lambda *args:folder/'prices.parquet')
            view=SimpleNamespace(r=reader,month=lambda m:dict(raw_characteristics=folder/'base.parquet'))
            def direct(con,r,entries):
                frame=base[['stock_code','trade_date']].copy().assign(direct_cap=100.0001,batch_id='raw',retrieved_at='2026-01-01')
                con.register('direct',frame)
            shared=dict(books=folder/'books.parquet',market_clocks=folder/'regimes.parquet')
            with patch('quant_core.style_cap_panel.read_direct',direct):
                outputs,stats=one_month(view,[],'2023-03',shared,dict(monthly={'2023-03':{'base_core':None}}),folder)
            with duckdb.connect() as con: f=con.read_parquet(str(outputs['characteristics'])).df()
            a=f[f.stock_code=='000888.SZ'].sort_values('trade_date')
            self.assertAlmostEqual(a.bp.iloc[0],75/100.0001)
            self.assertTrue(pd.isna(a.bp.iloc[1]))
            self.assertEqual(a.market_a.tolist(),[100.0001,100.0001])
            mixed=f[f.stock_code=='600030.SH'].iloc[0]
            self.assertEqual(mixed.market_a,100)
            self.assertTrue(pd.isna(mixed.bp))
            self.assertEqual(f[f.stock_code=='000006.SZ'].iloc[0].book_reason,'disclosure_date_missing_or_conflict')
            self.assertEqual(f[f.stock_code=='000009.SZ'].iloc[0].direct_reason,'missing_current_unadjusted_trade')
            outdated=f[f.stock_code=='000011.SZ'].iloc[0]
            self.assertEqual(outdated.direct_reason,'same_day_cap_share_disagreement')
            self.assertTrue(pd.isna(outdated.bp))
            self.assertEqual(stats['rows'],6)
