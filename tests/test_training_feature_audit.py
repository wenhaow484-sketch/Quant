from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from quant_core.experiment_features import training_feature_audit
from quant_core.experiment_plan import load_plan
from quant_core.lake import parquet_new
from quant_core.market_month import file_reference
from quant_core.replay_inputs import FrozenReader

ROOT=Path(__file__).resolve().parents[1]


class MonthlyTrainingAuditTests(unittest.TestCase):
    def fixtures(self,root,*,bad_month=False,duplicate=False):
        settings=SimpleNamespace(warehouse=root,data_root=root)
        plan=load_plan(ROOT/'config/quarterly_experiment_v1.json')
        months={};parts=[];expected=[]
        for n,period in enumerate(('2021-01','2021-02')):
            day=pd.Timestamp(period+'-04')
            if bad_month and n==1:day=pd.Timestamp('2021-01-05')
            rows=pd.DataFrame(dict(stock_code=['a','b','c','d'],security_id=['A','B','C','D'],trade_date=day,
                mom_5=[.1,.2,.3,.4],mom_10=[.2,.5,.1,.0],mom_20=[-.1,.0,.5,.6],
                earliest_decision_at=(day+pd.Timedelta(days=1,hours=9,minutes=30)).tz_localize('Asia/Shanghai'),
                feature_available_at=(day+pd.Timedelta(hours=15,minutes=1)).tz_localize('Asia/Shanghai'),
                entry_candidate=[True,True,True,False],features_valid=True,label_open_post_valid_20=True,
                label_open_post_available_at_20=pd.Timestamp('2021-03-01T15:01:00+08:00')))
            if n==1:rows.loc[2,'label_open_post_available_at_20']=pd.Timestamp('2025-01-02T15:01:00+08:00')
            extra=rows[['stock_code','security_id','trade_date']].assign(realized_vol_20=[.1+n,.3+n,np.nan,9.],
                amount_ratio_5_20=[-.5,.2,.5,1.],realized_vol_20_status=['valid','valid','insufficient_history','valid'],
                amount_ratio_5_20_status='valid')
            expected.append(rows.merge(extra,on=['stock_code','security_id','trade_date']).loc[lambda f:f.entry_candidate])
            if duplicate and n==0:extra=pd.concat([extra,extra.iloc[:1]],ignore_index=True)
            m=root/(period+'-mart.parquet');f=root/(period+'-feature.parquet')
            parquet_new(rows,m);parquet_new(extra,f)
            months[period]=({},m);parts.append((None,{'partition':file_reference(settings,f)}))
        return SimpleNamespace(plan=plan,selected_periods=list(months),month=lambda p:months[p],reader=FrozenReader(settings)),parts,pd.concat(expected)

    def test_monthly_accumulation_matches_whole_training_sample(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle,parts,expected=self.fixtures(Path(temp))
            summary,corr,extremes=training_feature_audit(bundle,parts)
            for name in ('realized_vol_20','amount_ratio_5_20'):
                s=summary[name]
                self.assertEqual(s['candidates'],6)
                self.assertEqual(s['supervised'],5)
                self.assertEqual(s['valid'],int(expected[name].notna().sum()))
                np.testing.assert_allclose(s['quantiles'],expected[name].quantile([0,.01,.5,.99,1]).to_numpy())
                self.assertEqual(s['nonfinite'],0)
            for row in corr.itertuples(index=False):
                day=expected.loc[expected.trade_date.eq(row.trade_date)]
                self.assertAlmostEqual(row.realized_vol_20_mom_5,day.realized_vol_20.corr(day.mom_5))
            self.assertEqual(len(extremes),12)

    def test_duplicate_join_and_cross_month_partition_are_rejected(self):
        for bad_month,duplicate in [(True,False),(False,True)]:
            with self.subTest(bad_month=bad_month),tempfile.TemporaryDirectory() as temp:
                bundle,parts,_=self.fixtures(Path(temp),bad_month=bad_month,duplicate=duplicate)
                with self.assertRaises(ValueError):training_feature_audit(bundle,parts)


if __name__=='__main__':unittest.main()
