from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd
import numpy as np

from quant_core.forward_campaign import campaign_status,opening,window
from quant_core.forward_inputs import complete_history,listed_identities,price_requests,state_requests,validate_receipt_request
from quant_core.forward_evaluation import mature_quotes,evaluate_due
from quant_core.lake import json_new,parquet_new
from quant_core.market_month import file_reference
from quant_core.published_experiments import PublicationReader
from quant_core.prediction_archive import _append,MissedDecision,verify_archive


class ForwardCampaignTests(unittest.TestCase):
    def test_nullable_membership_cannot_admit_pre_listing_days(self):
        days=pd.bdate_range('2026-10-01',periods=21)
        matrix=pd.DataFrame(True,index=['a','b','c'],columns=days,dtype='boolean')
        matrix.loc['b',days[0]]=pd.NA
        matrix.loc['c',days[-1]]=False
        self.assertEqual(complete_history(matrix,['a','b','c','d'],days).tolist(),[True,False,False,False])
        full=days.append(pd.DatetimeIndex(['2026-10-30']))
        self.assertEqual(window(full,days[-1])[1],opening('2026-10-30'))

    def test_producer_parameters_and_identity_receipts_are_bounded(self):
        days=pd.bdate_range('2026-11-02',periods=21)
        prices=price_requests(days,['000001.SZ','600000.SH'])
        for method,params in state_requests(days)+prices:
            validate_receipt_request(method,params)
        with self.assertRaises(ValueError):
            validate_receipt_request(prices[0][0],prices[0][1]|dict(symbol=['920001.BJ']))
        with self.assertRaises(ValueError):
            validate_receipt_request('get_stock_detail',dict(symbol=['000001.SZ'],fields=[],date='20261102'))
        params=dict(symbol=['600000.SH'],date='20261130',fields=['symbol','listed_date','de_listed_date'])
        raw=pd.DataFrame(dict(symbol=['600000.SH'],listed_date=['20261102'],de_listed_date=[None]))
        meta=dict(method='get_stock_detail',params=params,batch_id='batch')
        with patch('quant_core.forward_inputs.read_raw',return_value=(raw,meta)):
            args=(None,dict(identity_date='2026-10-30'),days,[('get_stock_detail',params)],[{'batch_id':'batch'}])
            self.assertEqual(listed_identities(*args).security_id.iloc[0],'600000.SH@20261102')
            raw.loc[0,'listed_date']='20160101'
            with self.assertRaisesRegex(ValueError,'unverified'):
                listed_identities(*args)

    def test_actual_commit_before_decision_and_idempotence(self):
        with TemporaryDirectory() as root:
            s=SimpleNamespace(warehouse=Path(root),reports=Path(root)/'reports')
            deadline=opening('2026-11-19')
            args=(s,'prediction_record_v1',dict(deployment={'id':'probe'},record_mode='prospective',
                planned_decision_at=deadline.isoformat(),input_snapshot={'id':'snap'}),pd.DataFrame({'score':[1.]}),[])
            now=deadline-pd.Timedelta(seconds=1)
            with patch('quant_core.prediction_archive.actual_now',return_value=deadline):
                with self.assertRaises(MissedDecision):
                    _append(*args,generated_at=now)
            # 模拟写入和 fsync 恰好跨过开盘，最终事件仍须缺席。
            with patch('quant_core.prediction_archive.actual_now',side_effect=[now,deadline]):
                with self.assertRaises(MissedDecision):
                    _append(*args,generated_at=now)
            self.assertEqual(verify_archive(s),[])
            with patch('quant_core.prediction_archive.actual_now',return_value=now):
                self.assertEqual(_append(*args,generated_at=now),_append(*args,generated_at=now))
            self.assertEqual(len(verify_archive(s)),1)

    def test_status_counts_observed_events_late_results_missed_and_pending(self):
        sessions=[dict(signal=f'2026-11-{v}',decision=f'2026-11-{v+1}') for v in (16,17,18,19,23)]
        with TemporaryDirectory() as root:
            s=SimpleNamespace(reports=Path(root))
            folder=s.reports/'forward_momentum_v1/attempts/2026-11-17/example'
            folder.mkdir(parents=True)
            json_new(folder/'result.json',{'status':'late'})
            ref={'id':'registered'}
            event={'reference':{'sha256':'1'},'record':dict(kind='prediction_record_v1',deployment=ref,
                   record_mode='prospective',planned_decision_at=opening(sessions[0]['decision']).isoformat())}
            with patch('quant_core.forward_campaign.registered',return_value=(ref,{'sessions':sessions},None)), \
                    patch('quant_core.forward_campaign.verify_archive',return_value=[event]), \
                    patch('quant_core.forward_campaign.actual_now',return_value=pd.Timestamp('2026-11-19T17:00:00+08:00')):
                result=campaign_status(s)
            self.assertEqual(result['counts'],dict(on_time=1,late=1,missing=1,due=1,pending=1))

    def test_mature_evaluation_keeps_unobserved_endpoints_in_original_population(self):
        days=pd.bdate_range('2026-09-01',periods=21)
        codes=['600000.SH','600001.SH','600002.SH']
        keys=pd.MultiIndex.from_product([codes,days],names=['stock_code','trade_date'])
        state=pd.DataFrame({'is_suspended':False},index=keys)
        state.loc[(codes[1],days[-1]),'is_suspended']=True
        def prices(provider,reader,requested,symbols,method):
            k=pd.MultiIndex.from_product([symbols,requested],names=keys.names)
            px=np.where(k.get_level_values(1)==days[-1],11.,10.)
            out=pd.DataFrame({f:px for f in ('open','high','low','close')},index=k)
            if len(requested)==1 and requested[0]==days[-1] and method=='get_stock_daily_post':
                out.loc[(codes[2],days[-1]),'open']=25.
            return out
        with TemporaryDirectory() as root:
            s=SimpleNamespace(warehouse=Path(root),data_root=Path(root))
            src=s.warehouse/'scores.parquet'
            parquet_new(pd.DataFrame(dict(stock_code=codes,trade_date=days[0],security_id=codes)),src)
            record=dict(outputs={'rows':file_reference(s,src)},target={'name':'ret','valid':'valid','maturity':'mature'})
            with patch('quant_core.forward_evaluation.get_pool',return_value=state.reset_index()), \
                    patch('quant_core.forward_evaluation.price_frame',side_effect=prices):
                result=mature_quotes(s,PublicationReader(s),SimpleNamespace(fetch=lambda tasks:[]),record,days)
            self.assertEqual(result.valid.tolist(),[True,False,False])
            self.assertAlmostEqual(result.ret.iloc[0],.1)
            self.assertTrue(result.ret.iloc[1:].isna().all())

    def test_no_label_fetch_before_exit_day_closes(self):
        days=pd.bdate_range('2026-09-01',periods=24)
        deadline=opening(days[1])
        item={'record':{'kind':'prediction_record_v1','deployment':{'id':'plan'},
                        'planned_decision_at':deadline.isoformat()},'reference':{'sha256':'1'}}
        with TemporaryDirectory() as root:
            s=SimpleNamespace(reports=Path(root))
            with patch('quant_core.forward_evaluation.registered',return_value=({'id':'plan'},{},days)), \
                    patch('quant_core.forward_evaluation.verify_archive',return_value=[item]), \
                    patch('quant_core.forward_evaluation.ReceiptSource') as provider, \
                    patch('quant_core.forward_evaluation.actual_now',return_value=opening(days[21])):
                self.assertEqual(evaluate_due(s),[])
                provider.return_value.__enter__.return_value.fetch.assert_not_called()
