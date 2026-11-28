import unittest

import numpy as np
import pandas as pd

from quant_core.market_formula import evaluate_formula
from quant_core.mining_hypotheses import hypotheses
from quant_core.mining_panel import BatchValues
from quant_core.market_formula import compile_formula
from quant_core.mining_stats import choose, paired_stats, stability
from quant_core.single_gate_study import measure
from quant_core.lab_data import scoring_mask
from quant_core.lab_spec import defaults, verify
from ui.study_catalog import Catalog


class MiningTests(unittest.TestCase):
    def test_shared_values_equal_interpreter_with_gaps_and_chain_breaks(self):
        rng=np.random.default_rng(111)
        days=pd.bdate_range('2020-01-01',periods=150)
        f=pd.DataFrame([(i,d) for i in ('A','B','C') for d in days],columns=['security_id','trade_date'])
        f=f.drop(index=154).reset_index(drop=True)
        for k in ['open','close','high','low','open_post','close_post','volume_shares','amount_cny']:
            f[k]=rng.uniform(8,20,len(f))
        f['stock_code']=f.security_id
        f['entry_candidate']=True
        f['identity_warning']=False
        f['is_suspended']=False
        f['trade_status_native']='0'
        f['post_chain']='a'
        f['units_verified']=True
        f.loc[35:40,'post_chain']='b'
        f.loc[30,'is_suspended']=True
        f.loc[11,'units_verified']=False
        f.loc[215,'entry_candidate']=False
        f.loc[130,'amount_cny']=0
        fs=[compile_formula(v['expression']) for v in hypotheses().values()]
        batch=BatchValues(f,days,fs)
        with np.errstate(all='ignore'):
            for formula in fs:
                actual=np.where(batch.candidates,batch.value(formula.tree,formula.degrees),np.nan)
                expected=evaluate_formula(formula,f,days)
                np.testing.assert_allclose(actual,expected.value,equal_nan=True,rtol=1e-7,atol=1e-8)

    def test_pairwise_ties_missing_constant_and_locked_shorter_tie(self):
        rng=np.random.default_rng(4)
        x=rng.integers(0,20,(90,5)).astype(float)
        y=rng.normal(size=90)
        x[::5,:2]=np.nan
        x[::7,2]=np.nan
        x[:,4]=1
        y[::4]=np.nan
        actual,sizes=paired_stats(x,y)
        for i in range(5):
            expected=measure(x[:,i],y,20)
            np.testing.assert_allclose(actual[i],[expected['ic'],expected['rank_ic']],equal_nan=True)
            self.assertEqual(sizes[i],expected['pairs'])
        candidates=pd.DataFrame([('a',20,.06,.04),('a',2,.04,.07),('b',2,.03,.08)],
            columns=['factor','horizon','ic','rank_ic'])
        locked=choose(candidates)
        self.assertEqual(locked.loc['a','horizon'],2)
        self.assertFalse(locked.loc['b','weak']>.03)

    def test_no_imputation_in_common_pool_and_fixed_rule(self):
        p=defaults()|dict(algorithm='SingleFactor',factors=['mine_a','mine_b'],candidate_policy='complete_factors',
                           mode='train',feature_transform='raw')
        verify(p)
        frame=pd.DataFrame(dict(entry_candidate=[True,True,True],feature_available_at=[1,1,3],
            earliest_decision_at=[2,2,2],mine_a=[1,np.nan,3],mine_b=[1,2,3]))
        self.assertEqual(scoring_mask(frame,p).tolist(),[True,False,False])
        with self.assertRaises(ValueError):
            verify(p|{'missing_flags':True})

    def test_stability_and_multiple_event_dates(self):
        daily=pd.DataFrame(dict(date=pd.bdate_range('2021-01-01',periods=120),ic=.05,rank_ic=.04))
        s=stability(daily)
        self.assertEqual(s['months'],s['positive_ic_months'])
        np.testing.assert_allclose(s['rank_ic_ci'],[.04,.04])
        c=Catalog.__new__(Catalog)
        c.studies={'s':{'created':'2026-11-15T16:10:00+00:00'}}
        c.by_study={'s':{'a':['x','y']}}
        c.models={'a':{'owner':'s','created':'2026-11-17T16:10:00+00:00'}}
        c.accounts={k:{'created':'2026-11-17T16:20:00+00:00'} for k in ['x','y']}
        c.rank_accounts={'permissions':{'study':'s','model':'a','date':'2026-11-28'}}
        self.assertEqual(c.event_dates('s'),{'2026-11-16','2026-11-18','2026-11-28'})
