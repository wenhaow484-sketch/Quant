import copy
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.forward_finance_inputs import DISCLOSURES, FIELDS, finance_requests, finance_retries, finance_root
from quant_core.forward_finance_quality import dated_values, validate_caps
from quant_core.experiment_runner import key_bytes
from quant_core.forward_selection_campaign import METHODS, emit_scores, future_sessions, register_accounts, require_before, status
from quant_core.lab_data import save_frame,save_json
from quant_core.prediction_archive import MissedDecision
from quant_core.published_experiments import PublicationReader
from quant_core.reference_data import ReferenceProvider,validate_request


class ForwardSelectionTests(unittest.TestCase):
    def test_incomplete_financial_sources_retry_only_affected_requests(self):
        tasks=finance_requests(['000001.SZ','000002.SZ'],'2026-11-18')
        entries=[dict(task=t,status='EMPTY',rows=0,record=t['id']) for t in tasks]
        self.assertEqual(finance_retries(None,entries),{'dates_0','filings_0','keys_0_0','keys_0_1'})
        rows={}
        for entry in entries:
            task=entry['task']
            if task['method']=='get_fina_reports':
                fields=task['params']['fields']
                rows[task['id']]=pd.DataFrame([dict(zip(FIELDS,[s,'2026q3','20261030',0,1.,10.]))
                                              for s in task['params']['symbol']],columns=fields)
                entry.update(rows=len(rows[task['id']]),status='OK')
        with patch('quant_core.forward_finance_inputs.read_raw',side_effect=lambda _,k:(rows[k],{})):
            self.assertEqual(finance_retries(None,entries),{'dates_0'})
            rows['keys_0_0']=rows['keys_0_0'].assign(date='20261031')
            self.assertEqual(finance_retries(None,entries),{'dates_0','filings_0','keys_0_0','keys_0_1'})

    def test_sdk_projection_cannot_mutate_later_approved_request(self):
        codes=[f'{i:06d}.SZ' for i in range(1,165)]
        tasks=[r for r in finance_requests(codes,'2026-11-18') if r['method']=='get_stock_disclosure_date']
        self.assertEqual(len(tasks),2)
        original=copy.deepcopy(tasks)
        provider=object.__new__(ReferenceProvider)
        provider.approved={validate_request(t['method'],t['params']) for t in tasks}
        out=provider._params(tasks[0]['method'],tasks[0]['params'])
        out['fields'].append('supplier_added')
        self.assertEqual(tasks,original)
        self.assertEqual(tasks[1]['params']['fields'],DISCLOSURES)

    def test_prior_dates_and_conflicting_cap_repetitions(self):
        def cap(day,value):
            return pd.DataFrame([dict(stock_code='000001.SZ',cap_day=pd.Timestamp(day),market_cap=value)])
        earlier=cap('2026-11-17',20.)
        empty=earlier.iloc[:0]
        valid,stats=validate_caps('2026-11-18',empty,earlier,earlier,['000001.SZ'])
        self.assertTrue(valid.empty)
        self.assertEqual(stats['last_range_date'],'2026-11-17')
        current=cap('2026-11-18',21.)
        with self.assertRaises(AssertionError):
            validate_caps('2026-11-18',empty,current,cap('2026-11-18',22.),['000001.SZ'])

    def test_same_report_book_and_three_profit_versions(self):
        code='000001.SZ'
        dates=[('2025q3','20251020',30),('2025q4','20260310',50),('2026q3','20261020',42)]
        raw=pd.DataFrame([[code,q,d,0,p,110.] for q,d,p in dates],columns=FIELDS)
        dates_frame=pd.DataFrame([dict(symbol=code,end_date=pd.Period(q.upper(),freq='Q').end_time.strftime('%Y%m%d'),
                                     actual_disclosure_date=d) for q,d,_ in dates])
        anchor=pd.DataFrame([dict(security_id=code,stock_code=code,trade_date=pd.Timestamp('2026-10-30'),
                         report_period=pd.Timestamp('2026-09-30'),first_disclosure=pd.Timestamp('2026-10-20'),
                         ordinary_book_cny=93.,parent_equity_end_cny=np.nan,parent_profit_ttm_cny=62.)])
        population=anchor[['security_id','stock_code']]
        def evaluate(raw_values):
            return dated_values(population,raw_values,dates_frame,anchor,'2026-11-18').iloc[0]
        day=evaluate(raw)
        self.assertEqual((day.ordinary_book,day.parent_ttm),(93.,62.))
        correction=pd.DataFrame([[code,'2026q3','20261117',1,43.,111.]],columns=FIELDS)
        new=evaluate(pd.concat([raw,correction]))
        self.assertTrue(np.isnan(new.ordinary_book) and np.isnan(new.parent_ttm))
        same_day=correction.assign(date='20261118')
        self.assertEqual(evaluate(pd.concat([raw,same_day])).ordinary_book,93.)

    def test_registration_requires_gate_and_excludes_observed_signals(self):
        reader=SimpleNamespace(json=lambda ref:{'ready':False,'issues':['same_day_market_cap_missing']})
        self.assertIsNone(register_accounts(None,{},reader))
        now=pd.Timestamp('2026-11-18 19:00',tz='Asia/Shanghai')
        sessions=future_sessions(pd.bdate_range('2026-11-18','2027-01-05'),now,'2026Q4',21)
        self.assertEqual(len(sessions),21)
        self.assertEqual(sessions[0],{'signal':'2026-11-19','decision':'2026-11-20'})
        with patch('quant_core.forward_selection_campaign.actual_now',return_value=now):
            with self.assertRaises(MissedDecision):
                require_before(now)

    def test_only_registered_decisions_can_miss_their_opening(self):
        with TemporaryDirectory() as folder:
            settings=SimpleNamespace(warehouse=Path(folder),reports=Path(folder)/'reports')
            root=finance_root(settings)

            def write(directory,name,record):
                directory.mkdir(parents=True,exist_ok=True)
                return save_json(settings,directory,name,record)

            gate=dict(signal='2026-11-18',decision='2026-11-19',ready=True)
            check_dir=root/'reviews'/gate['signal']
            readiness=write(check_dir/'01','result',gate)
            (root/'inputs'/gate['signal']).mkdir(parents=True)
            first=dict(signal='2026-11-19',decision='2026-11-20')
            second=dict(signal='2026-11-20',decision='2026-11-23')
            third=dict(signal='2026-11-23',decision='2026-11-24')
            with patch('quant_core.forward_selection_campaign.actual_now',return_value=pd.Timestamp('2026-11-23T09:30:00+08:00')):
                before=status(settings)
                self.assertEqual((before['expected'],before['counts']['missing']),(0,0))
                self.assertEqual((before['days'][0]['scope'],before['days'][0]['state']),('input_only','inputs_ready'))
                enrollment=write(root,'registration',dict(sessions=[first,second,third],readiness=readiness))
                write(check_dir/'02','result',dict(gate,ready=False))
                ref=write(root/'reviews'/first['signal']/'01','result',dict(first,ready=True))
                write(root/'predictions'/first['signal'],'event',
                      dict(session=first,registration=enrollment,input=ref,rankings=ref))
                after=status(settings)
            self.assertEqual(after['expected'],3)
            self.assertEqual(after['counts'],dict(on_time=1,missing=1,pending=1,source_gap=0,inputs_ready=0))
            admission,*formal=after['days']
            self.assertEqual((admission['scope'],admission['review'],admission['state']),
                             ('readiness',readiness,'inputs_ready'))
            self.assertEqual([row['scope'] for row in formal],['registered']*3)
            self.assertEqual([row['state'] for row in formal],['on_time','missing','pending'])

    def test_gated_registration_and_all_three_rankings_are_published_once(self):
        now=pd.Timestamp('2026-11-18 19:00',tz='Asia/Shanghai')
        with TemporaryDirectory() as folder:
            root=Path(folder)
            settings=SimpleNamespace(warehouse=root,reports=root/'reports')
            reader=PublicationReader(settings)
            marker=save_json(settings,root,'receipt',{'test':'synthetic'})
            base=dict(ready=True,issues=[],checked_at=now.isoformat(),received_at=(now-pd.Timedelta(minutes=1)).isoformat(),
                      deadline='2026-11-19T09:30:00+08:00',signal='2026-11-18',decision='2026-11-19')
            base.update({k:marker for k in ('candidate_rows','versions','disclosure_dates','cap_crosscheck','input_receipt')})
            readiness=save_json(settings,root,'first',base)
            members={name:dict(fit={'version':'2026Q4'},account={'rebalance_interval':21},
                               trained_at='2026-11-17T00:00:00Z') for name in METHODS}
            with patch('quant_core.forward_selection_campaign.actual_now',return_value=now), \
                    patch('quant_core.forward_selection_campaign.registered',return_value=(marker,{},pd.bdate_range('2026-11-18',periods=27))), \
                    patch('quant_core.forward_selection_campaign.resources',return_value=(marker,members)):
                enrollment=register_accounts(settings,readiness,reader)
                self.assertEqual(enrollment,register_accounts(settings,readiness,reader))
            self.assertIsNone(emit_scores(settings,enrollment,readiness,reader))
            session=reader.json(enrollment)['sessions'][0]
            frame=pd.DataFrame([dict(security_id='a',stock_code='a',trade_date=pd.Timestamp(session['signal']))])
            forecast=base | session | dict(candidate_rows=save_frame(settings,root,'candidate',frame),candidates=1,
                    candidate_keys_sha256=hashlib.sha256(key_bytes(frame)).hexdigest(),
                    deadline='2026-11-20T09:30:00+08:00',received_at='2026-11-19T15:45:00+08:00',
                    checked_at='2026-11-19T16:00:00+08:00')
            ref=save_json(settings,root,'next',forecast)
            scores=frame.assign(**{name+tail:[1.] for name in METHODS for tail in ('_score','_rank')})
            with patch('quant_core.forward_selection_campaign.actual_now',return_value=now+pd.Timedelta(days=1)), \
                    patch('quant_core.forward_selection_campaign.score_population',return_value=scores) as score:
                event=emit_scores(settings,enrollment,ref,reader)
                self.assertEqual(event,emit_scores(settings,enrollment,ref,reader))
                self.assertEqual(score.call_count,1)
                self.assertEqual(reader.json(event)['registration'],enrollment)
