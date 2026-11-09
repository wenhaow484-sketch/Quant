"""合成输入验证用途分离。真实成绩由独立冻结发布验证。"""
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

import duckdb
import numpy as np
import pandas as pd

from quant_core.csmar_indicator_pit import compute, dependencies, Unavailable
from quant_core.lake import parquet_new
from quant_core.style_diagnostics import correlations
from quant_core.style_finance import parent_amounts, RECIPE
from quant_core.style_market import accepted_witness, common_value, eligible_cap, value_digest
from quant_core.style_panel import standardize
from quant_core.style_review import catalogue


class StyleDefinitionTests(unittest.TestCase):
    def test_pre_ex_shares_and_raw_close_have_independent_clocks(self):
        d=date(2023,4,26)
        terms=dict(signal=d,quote_day=d,effective=d,known=d-timedelta(days=3),until=d)
        self.assertEqual(eligible_cap(9,200,**terms),1800)
        for key in ('effective','known','quote_day'):
            self.assertIsNone(eligible_cap(9,200,**(terms|{key:d+timedelta(days=1)})))
        self.assertIsNone(eligible_cap(9,200,**(terms|dict(until=d-timedelta(days=1)))))
        self.assertIsNone(eligible_cap(18,200,plain=False,**terms))

    def test_event_witness_uses_actual_A_not_float_or_issuer_total(self):
        row=dict(day='2023-04-26',share_sha=value_digest(200),share_doc='notice')
        doc={'notice':{'public_day':'2023-04-18'}}
        frame=pd.DataFrame([dict(total_a_shares=200,total_shares=300,free_float_shares=None,close=9,
                                 core_close=9,trade_date=pd.Timestamp(row['day']))])
        self.assertEqual(accepted_witness(row,frame,doc),'event_verified_reconstruction')
        self.assertEqual(accepted_witness(row,frame.assign(total_a_shares=0.02),doc),'official_share_amount_disagrees')
        self.assertEqual(accepted_witness(row,frame.assign(core_close=18),doc),'raw_unadjusted_close_absent_or_conflict')

    def test_ordinary_scope_profit_distribution_and_currency_units(self):
        self.assertIsNone(common_value(10,100,75,0,rights=False,kind='ep'))
        self.assertEqual(common_value(10,150,-50,10,rights=True,kind='ep'),-0.04)
        self.assertEqual(common_value(10,150,0,0,rights=True,kind='ep'),0)
        for parent,sub in [(None,0),(1,None),(0,0),(-12,0),(20,25)]:
            self.assertIsNone(common_value(10,100,parent,sub,rights=True,kind='bp'))
        # 分子归母权益扣非普通权益后换元，分母全部普通股股数换股；不从总本盲减优先股。
        self.assertEqual(common_value(10,10*10000,75*10000,25*10000,rights=True,kind='bp'),0.5)

    def test_parent_roe_ttm_endpoints_and_old_components(self):
        p=date(2025,9,30); self.assertEqual([d for n,d in dependencies(RECIPE,p)],
            [p,date(2024,12,31),date(2024,9,30),p,date(2024,9,30)])
        self.assertEqual(parent_amounts([-10,40,70,180,220],p),(-40,-0.2,None))
        self.assertEqual(parent_amounts([0,10,20],date(2023,12,31)),(0,0,None))
        self.assertEqual(parent_amounts([0,-10,50],date(2023,12,31))[2],'nonpositive_parent_equity_endpoint')
        self.assertEqual(parent_amounts([None,10,50],date(2023,12,31))[1],None)

    def test_cumulative_cash_quality_remains_signed_with_positive_profit(self):
        spec=dict(formula='ratio',denominator='positive',terms=['ocf','profit'])
        p=date(2024,6,30)
        self.assertEqual(dependencies(spec,p),[('ocf',p),('profit',p)])
        self.assertEqual(compute(spec,p,[Decimal('-100'),Decimal('0.0001')]),-1000000)
        for value in (0,-1):
            with self.assertRaises(Unavailable):
                compute(spec,p,[2,value])

    def test_same_day_estimator_minimum_variance_population_and_no_future_fit(self):
        with tempfile.TemporaryDirectory() as tmp,duckdb.connect() as c:
            out=Path(tmp); dates=['2022-04-20','2022-04-21','2022-04-22']
            frame=pd.DataFrame([(str(i),str(i),date.fromisoformat(day),i<100,float(i if j==0 else 5 if j==1 else i*1000))
                 for j,day in enumerate(dates) for i in range(101 if j<2 else 99)],
                 columns=['security_id','stock_code','trade_date','price_volume_valid','x'])
            frame['future_label']=range(len(frame))
            parquet_new(frame,out/'raw.parquet')
            standardize(c,out/'raw.parquet',out,features=('x',))
            rows=c.read_parquet(str(out/'parameters.parquet')).order('trade_date').df()
            self.assertEqual(list(rows.n_x),[100,100,99])
            self.assertAlmostEqual(rows.lo_x[0],0.99)
            self.assertAlmostEqual(rows.hi_x[0],98.01)
            e=c.read_parquet(str(out/'style_exposures.parquet')).df()
            daily=e.groupby('trade_date').x
            self.assertEqual(daily.count().tolist(),[100,0,0])
            self.assertAlmostEqual(daily.mean().iloc[0],0)
            self.assertAlmostEqual(daily.std(ddof=0).iloc[0],1)

    def test_pairwise_correlation_and_N_with_missing_third_feature(self):
        df=pd.DataFrame(dict(size=[1,2,3,4],bp=[4,3,2,1],ep=[None,None,0,-1]))
        rows=correlations(df,['size','bp','ep'],3)
        self.assertEqual(rows[0],('size','bp',4,-1))
        self.assertEqual(rows[1][:3],('size','ep',2))
        self.assertTrue(np.isnan(rows[1][3]))

    def test_catalog_preserves_seven_plus_control(self):
        cat=catalogue()
        self.assertEqual(len(cat),8)
        self.assertEqual(cat.id.nunique(),8)
        self.assertIn('F060101B',cat.set_index('id').at['cash_profit','source'])
