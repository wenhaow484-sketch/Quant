from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.backtest_contract import BacktestContract
from quant_core.forward_finance_inputs import finance_root
from quant_core.forward_inputs import validate_receipt_request
from quant_core.forward_shadow import METHODS, account_status, execution_policy, process_shadow, publish
from quant_core.forward_shadow_account import empty_accounts, entry_orders, settle_accounts
from quant_core.forward_shadow_release import certify, frozen_function, release
from quant_core.lab_data import save_frame, save_json
from quant_core.market_month import file_reference
from quant_core.prediction_archive import MissedDecision
from quant_core.published_experiments import PublicationReader


CODE = '000001.SZ'


def quote(open_price=10., close=10., suspended=False):
    return dict(security_id=CODE, identity_warning=False, is_suspended=suspended, is_st=False,
                trade_status_native='0', open=open_price, open_post=open_price*2, open_post_verified=True,
                close_post=close*2, limit_up=11., limit_down=9.)


class ShadowAccountTests(unittest.TestCase):
    def setUp(self):
        self.contract = replace(BacktestContract(),initial_cash=100_000.,max_positions=1,
            hold_market_days=1,rebalance_interval=2,volume_policy='posttrade_only',incomplete_cycle_policy='continuous')

    def test_preopen_amount_and_rejections_are_independent_of_open_and_costed_once(self):
        old = empty_accounts(['model'], [0], self.contract)
        orders = entry_orders(old, {'model':[(1,CODE,CODE)]}, {CODE:10.}, 0,self.contract)
        self.assertEqual((orders[0]['units'],orders[0]['buy_cap']), (9700,10.3))
        low = settle_accounts(old,orders,{CODE:quote(10.)},0,self.contract)
        high = settle_accounts(old,orders,{CODE:quote(10.4)},0,self.contract)
        bought = low[1][0]
        self.assertEqual((bought['gross'],bought['slippage']),(97000.,97.))
        self.assertAlmostEqual(bought['fee'],29.1)
        self.assertAlmostEqual(low[0]['model/0']['equity'],100000.-126.1)
        self.assertEqual(high[1][0]['status'],'buy_cap')
        self.assertEqual(high[0]['model/0']['cash'],100000.)
        self.assertEqual(high[1][0]['units'],bought['units'])
        self.assertEqual(old['model/0']['lots'],{})
        changed = settle_accounts(old,orders,{CODE:quote()|{'security_id':'new'}},0,self.contract)
        self.assertEqual(changed[1][0]['status'],'identity_conflict')

    def test_provider_scope_and_actual_commit_clock(self):
        params = dict(symbol=[CODE], start_date='20261117', end_date='20261117',
                      fields=['symbol','date','open','high','low','close','limit_up','limit_down','trade_status'],
                      indicator='',st=True)
        validate_receipt_request('get_stock_daily',params)
        with self.assertRaises(ValueError):
            validate_receipt_request('get_stock_daily_post',params)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'entry.json'
            t=pd.Timestamp('2026-11-17 09:30',tz='Asia/Shanghai')
            with patch('quant_core.forward_shadow.actual_now',return_value=t), self.assertRaises(MissedDecision):
                publish(path,{'orders':[]},t)
            self.assertFalse(path.exists())

    def test_pre_signal_correction_preserves_preregistration_and_loads_original_bytes(self):
        with TemporaryDirectory() as tmp:
            settings=SimpleNamespace(warehouse=Path(tmp),reports=Path(tmp)/'reports')
            base=finance_root(settings)
            base.mkdir(parents=True)
            original=execution_policy()
            original['source_hashes']['forward_shadow_market']='1'*64
            plan=dict(execution_policy=original, implementation={}, registered_at='2026-11-18T01:00:00Z',
                      sessions=[dict(signal='2026-11-19',decision='2026-11-20')])
            registration=save_json(settings,base,'registration',plan)
            earlier=pd.Timestamp('2026-11-18T15:30:00Z')
            with patch('quant_core.forward_shadow_release.actual_now',return_value=earlier), \
                    patch('quant_core.forward_shadow.actual_now',return_value=earlier):
                ref=certify(settings)
                self.assertEqual(certify(settings),ref)
            reader=PublicationReader(settings)
            revision,policy,source=release(settings,reader,registration,plan)
            self.assertEqual(revision,ref)
            self.assertEqual(policy,execution_policy())
            self.assertEqual(file_reference(settings,base/'registration.json'),registration)
            original_fn=frozen_function(reader,source,'forward_shadow','execution_policy')
            self.assertEqual(original_fn(),policy)
            with self.assertRaisesRegex(ValueError,'invalid_shadow_execution_revision'):
                release(settings,reader,registration,plan|{'sessions':[dict(signal='2026-11-18')]})

    def test_daily_commits_tail_retry_prefix_and_missed_open(self):
        def run(folder, missed=False):
            settings=SimpleNamespace(warehouse=Path(folder), reports=Path(folder)/'reports')
            base=finance_root(settings)
            base.mkdir(parents=True)
            plan=dict(execution=self.contract.record(),execution_policy=execution_policy(),phases=[0,1],
                      methods=dict.fromkeys(METHODS),momentum_deployment={},implementation={},
                      sessions=[dict(signal='2026-11-16',decision='2026-11-17')])
            reg=save_json(settings,base,'registration',plan)
            f=base/'predictions'/'2026-11-16'
            f.mkdir(parents=True)
            frame=pd.DataFrame([dict(stock_code=CODE,security_id=CODE,trade_date=pd.Timestamp('2026-11-16'))])
            for m in METHODS:
                frame[m+'_rank']=1
            score=save_frame(settings,f,'ranked',frame)
            save_json(settings,f,'event',dict(registration=reg, session=plan['sessions'][0], candidates=1,
                     generated_at='2026-11-16T16:00:00+08:00',rankings=score))
            reader=PublicationReader(settings)
            now=[pd.Timestamp('2026-11-16 18:00',tz='Asia/Shanghai')]
            def advance(day):
                now[0]=pd.Timestamp(day,tz='Asia/Shanghai')
                return process_shadow(settings)
            def market(day,prior,codes,anchors):
                return {CODE:quote(10.2,10.4,day.day==18)}
            with ExitStack() as stack:
                stack.enter_context(patch('quant_core.forward_shadow.registered',return_value=({}, {},
                         pd.bdate_range('2026-11-16',periods=45))))
                stack.enter_context(patch('quant_core.forward_shadow.actual_now',side_effect=lambda:now[0]))
                source=stack.enter_context(patch('quant_core.forward_shadow.ReceiptSource'))
                quotes=stack.enter_context(patch('quant_core.forward_shadow.MarketReceipts')).return_value
                quotes.prior_closes.return_value={CODE:10.}
                quotes.market_bars.side_effect=market
                quotes.references=[]
                if missed:
                    self.assertEqual(len(advance('2026-11-17 17:00')),1)
                    row=reader.json(file_reference(settings,base/'accounts'/'2026-11-17'/'close.json'))
                    self.assertEqual(row['missing_preopen'],['exit','entry'])
                    self.assertEqual(row['fills'],[])
                    source.assert_not_called()
                    return
                self.assertEqual(len(process_shadow(settings)),2)
                self.assertEqual(process_shadow(settings),[])
                quotes.prior_closes.assert_called_once()
                self.assertEqual(len(advance('2026-11-17 17:00')),2)
                path=base/'accounts'/'2026-11-17'/'close.json'
                prefix=file_reference(settings,path)
                first=reader.json(prefix)
                self.assertEqual(len(first['fills']),3)
                self.assertAlmostEqual(first['accounts']['XGBoost/0']['cash'],100000.-9700*10.2*1.0013)
                self.assertEqual(advance('2026-11-17 17:00'),[])
                advance('2026-11-18 17:00')
                middle=reader.json(file_reference(settings,base/'accounts'/'2026-11-18'/'close.json'))
                self.assertEqual({f['status'] for f in middle['fills']},{'suspended'})
                self.assertGreater(middle['accounts']['Ridge/0']['stale_value'],0)
                self.assertGreater(middle['accounts']['Ridge/0']['overdue_value'],0)
                advance('2026-11-19 17:00')
                report=account_status(settings)
                final=reader.json(report['latest'])
                self.assertEqual(final['day'],'2026-11-19')
                self.assertEqual(len(final['accounts']['XGBoost/0']['lots']),0)
                self.assertAlmostEqual(final['fills'][0]['fee'],9700*10.2*.0008)
                self.assertEqual(report['days'],3)
                self.assertEqual(report['pairs'][0]['mean_daily_bps'],0.)
                self.assertIsNone(report['pairs'][0]['intervals']['21'])
                self.assertEqual(file_reference(settings,path),prefix)
                self.assertEqual(advance('2026-11-25 17:00'),[])
        for missed in (False,True):
            with self.subTest(missed=missed), TemporaryDirectory() as tmp:
                run(tmp,missed)
