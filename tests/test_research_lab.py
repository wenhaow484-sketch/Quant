"""Controls that differ from the frozen 20-day/Top4 archive."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import unittest

import numpy as np
import pandas as pd

from test_backtest_contract import bar
from quant_core.cross_month import has_window_event
from quant_core.lab_runner import training_key
from quant_core.lab_spec import BASE_FEE, defaults,variants,contract,fee_calendar
from quant_core.lab_store import LabStore
from quant_core.lab_training import train
from quant_core.top4_portfolio import simulate
from quant_core.contract_replay import independent_accounts


class LabTests(unittest.TestCase):
    def test_new_accounts_use_one_basis_point_and_keep_saved_fees(self):
        day = pd.Timestamp('2026-10-30')
        calendar = pd.DatetimeIndex([day])
        fresh = defaults()
        self.assertEqual(fresh['fees'], dict(commission=.0001, minimum=5., stamp=.0005, slippage=.001))
        rate = fee_calendar(fresh, calendar)(day)
        self.assertEqual(contract(fresh, 20).execution.commission, .0001)
        self.assertEqual(rate.fee(100_000., False), 10.)
        self.assertEqual(rate.fee(100_000., True), 60.)
        self.assertEqual(rate.fee(10_000., False), 5.)
        saved = defaults(fees=BASE_FEE)
        self.assertEqual(variants(saved)[0]['fees']['commission'], .0003)
        saved['fees']['commission'] = .0002
        self.assertEqual(defaults()['fees']['commission'], .0001)
        self.assertEqual(BASE_FEE['commission'], .0003)

    def test_inclusive_windows_match_each_security_and_calendar(self):
        mask=np.random.default_rng(2).integers(0,2,size=(5,200)).astype(bool)
        start=np.array([0,0,199,12,67])
        end=np.array([0,199,199,80,102])
        rows=np.arange(len(start))
        for events in (mask,mask[2]):
            expected=[(events[i] if events.ndim==2 else events)[a:b+1].any() for i,a,b in zip(rows,start,end)]
            np.testing.assert_array_equal(has_window_event(events,rows,start,end),expected)

    def test_quarterly_fit_purges_unrealized_labels_and_scores_all_candidates(self):
        days=pd.bdate_range('2024-01-02','2024-07-05')
        frame=pd.DataFrame(dict(trade_date=days[:-1],decision=days[1:]+pd.Timedelta(hours=9,minutes=30),
            maturity=days[1:]+pd.offsets.BDay(5)+pd.Timedelta(hours=15,minutes=1),
            security_id='a',stock_code='000001.SZ',target=np.arange(len(days)-1,dtype=float),mom_5=1.))
        frame.loc[frame.index[-2:],'target']=np.nan
        p=defaults()|dict(mode='train',train='2024-01-02',validation='2024-03-15',evaluation='2024-05-01',
                         end='2024-07-05',schedule='quarterly',factors=['mom_5'],horizon=5,target_transform='raw')
        fits=[]
        def spy_fit(config,x,y,path):
            fits.append(y.tolist())
            return lambda v:np.zeros(len(v)),path/'model'
        predictions=[]
        def capture(settings,out,name,part):
            if name.startswith('predictions_'):
                predictions.extend(part.trade_date.tolist())
            return {}
        data=SimpleNamespace(calendar=days,settings=None)
        with TemporaryDirectory() as folder,patch('quant_core.lab_training.samples',return_value=(frame,[])), \
                patch('quant_core.lab_training.fit',side_effect=spy_fit),patch('quant_core.lab_training.save_frame',side_effect=capture), \
                patch('quant_core.lab_training.file_reference',return_value={}):
            model=train(data,p,Path(folder),lambda progress:None)
        self.assertEqual(len(fits),3)
        for version,actual in zip(model['versions'],fits):
            cutoff=pd.Timestamp(version['cutoff'])
            expected=frame.loc[(frame.decision<cutoff)&(frame.maturity<cutoff),'target'].dropna()
            self.assertEqual(actual,expected.tolist())
        self.assertCountEqual(predictions,frame.loc[frame.decision>=p['validation'],'trade_date'].tolist())

    def test_dated_fees_use_fill_day_and_preserve_preopen_slots(self):
        days=pd.bdate_range('2025-01-02',periods=7)
        p=defaults()|dict(initial_cash=12000.,positions=1,hold=2,interval=1,
            stamp_policy='custom',
            fees=dict(commission=0.,minimum=0.,stamp=0.,slippage=0.),
            segments=[dict(date=str(days[2].date()),commission=.0003,minimum=5.,stamp=.002,slippage=.001)])
        cfg=contract(p,5)
        rates=fee_calendar(p,days)
        bars={d:{'a':bar()} for d in days}
        prior=days[0]-pd.Timedelta(days=1)
        signals={d:[(1,'a','000001.SZ',10.)] for d in [prior,*days]}
        nav,orders,h=simulate(days,prior,bars,signals,'sample',0,'base',{},contract=cfg,execution_on=rates)
        sale=orders.loc[orders.side.eq('sell') & orders.status.eq('simulated')].iloc[0]
        self.assertEqual(sale.date,days[2])
        self.assertAlmostEqual(sale.fee,5.+sale.gross*.002)
        self.assertAlmostEqual(sale.slippage,sale.gross*.001)
        self.assertEqual(orders.iloc[0].fee,0.)
        self.assertFalse(orders.loc[orders.date.eq(days[2]) & orders.side.eq('buy')].status.eq('simulated').any())
        audit=independent_accounts(nav,orders,h,bars,days,cfg,execution_on=rates)
        self.assertEqual(audit['maximum_price_and_cost_error'],0.)
        with self.assertRaises(ValueError):
            fee_calendar(p|{'segments':[p['segments'][0]|dict(date='2025-01-04')]},days)

    def test_batch_reuses_training_only_when_inputs_are_identical(self):
        p=defaults()|dict(mode='train',sweep='positions',values=[4,10,20])
        self.assertEqual(len({training_key(x) for x in variants(p)}),1)
        p.update(sweep='release',values=['v9','target_recovery_v1'])
        self.assertEqual(len({training_key(x) for x in variants(p)}),1)
        p['factors'].append('bp')
        self.assertEqual(len({training_key(x) for x in variants(p)}),2)
        p.update(sweep='horizon',values=[2,5])
        self.assertEqual(len({training_key(x) for x in variants(p)}),2)
        with self.assertRaises(ValueError):
            variants(p|dict(values=[0,2]))

    def test_independent_names_same_submission_and_failed_retry(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            s=SimpleNamespace(warehouse=root/'data'/'warehouse',data_root=root/'data')
            with patch('quant_core.lab_store.PROJECT_ROOT',root),patch('quant_core.lab_store.source_pins',return_value={}):
                store=LabStore(s)
                self.assertEqual(store.list(),[])
                self.assertFalse(store.db.exists())
                token=uuid4().hex
                p=defaults()
                key,new=store.register(p,token)
                self.assertTrue(new)
                self.assertEqual(store.register(p,token),(key,False))
                store.set_state(key,'failed','中断')
                child,_=store.register(p,uuid4().hex,parent=key)
                store.rename(child,'同名实验')
                store.rename_model('model-id','新模型名')
                self.assertEqual(store.get(child)['parent'],key)
                self.assertEqual(store.get(key)['state'],'failed')
                self.assertEqual(store.get(child)['spec']['name'],p['name'])
                self.assertEqual(store.model_name('model-id','old'),'新模型名')
