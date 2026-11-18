from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.bulk_month import fingerprint
from quant_core.config import PROJECT_ROOT
from quant_core.early_financial_archive import CUTOFF, FIELDS, archive_ranges, archives, quarters_for
from quant_core.early_financial_inputs import coverage
from quant_core.early_financial_release import publish_available
from quant_core.early_financial_live import consume_available, current
from quant_core.lab_data import save_json
from quant_core.published_experiments import PublicationReader


class EarlyFinancialTests(unittest.TestCase):
    def test_reporting_period_precedes_same_day_access_and_retrieval_is_separate(self):
        dates=pd.date_range('2018-05-01',periods=3)
        pool=pd.DataFrame(dict(stock_code=['000001.SZ']*3,security_id=['stock']*3,
                               trade_date=dates,identity_unverified=[False,False,True]))
        caps=pool[['stock_code','trade_date']].assign(market_cap=[1.,0.,float('nan')])
        historical=dict(stock_code='000001.SZ',security_id='stock',report_period='2017q4',
                        announced_on=pd.Timestamp('2018-04-30'),retrieved_at=pd.Timestamp('2026-11-18'),
                        **dict.fromkeys(FIELDS,4.))
        revised=historical|dict(report_period='2018q1',announced_on=dates[0],total_assets=8.)
        versions=pd.DataFrame([historical,revised,revised|dict(parent_profit=7.)])
        detail,daily=coverage(pool,caps,versions)
        self.assertEqual(detail.report_period.iloc[:2].tolist(),['2017q4','2018q1'])
        self.assertEqual(detail.last_retrieved_at.iloc[0],pd.Timestamp('2026-11-18'))
        self.assertTrue(pd.isna(detail.loc[1,'parent_profit']))
        self.assertTrue(pd.isna(detail.loc[2,'announced_on']))
        self.assertEqual(daily.three_statements.tolist(),[1,0,0])
        self.assertEqual(daily.recent_report.tolist(),[1,1,0])
        self.assertEqual(daily.balance_failed.tolist(),[1,0,0])
        self.assertEqual(daily[['positive_cap','invalid_cap','missing_cap']].sum().tolist(),[1,1,1])
        self.assertEqual(daily['same_day_conflict'].sum(),1)
        with self.assertRaises(ValueError):
            coverage(pd.concat([pool,pool.iloc[:1]]),caps,versions)

    def test_lookup_quarters_reuse_canonical_two_year_requests(self):
        early=quarters_for('2012-01','2012-01-31')
        self.assertEqual((early[0],early[-1]),('2010q2','2011q4'))
        self.assertEqual(archive_ranges(early),[('2010q1','2011q4')])
        self.assertEqual(archive_ranges(quarters_for('2018-07','2018-07-31')),
                         archive_ranges(quarters_for('2018-08','2018-08-31')))
        self.assertEqual(archive_ranges(['2020q1']),[('2020q1','2020q4')])

    def test_zero_completed_months_remain_explicit_at_all_three_stages(self):
        with TemporaryDirectory() as tmp:
            s=SimpleNamespace(warehouse=Path(tmp),reports=Path(tmp)/'reports')
            s.reports.mkdir()
            c=dict(kind='early_history_progress_v1',history_id='synthetic',plan_fingerprint='test',
                   months={'2018-01':dict(state='COMPLETED',core_reference={})})
            ref=save_json(s,s.reports,'checkpoint',c)
            r=publish_available(s,ref)
            report=PublicationReader(s).json(r)
            self.assertFalse(report['research_ready'])
            self.assertEqual(report['stages']['2018']['waiting_finance'],['2018-01'])
            self.assertEqual(len(report['stages']['2015']['waiting_core']),36)
            self.assertEqual(report['stages']['2012']['completed'],[])

    def test_shared_report_period_ranges_fetch_only_unseen_codes_and_accept_verified_empty(self):
        staging=PROJECT_ROOT/'.tmp'
        staging.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='ef-',dir=staging) as tmp:
            s=SimpleNamespace(warehouse=Path(tmp),reports=Path(tmp)/'reports')
            reader=PublicationReader(s)
            calls=[]
            def fetch(_,r,codes,start,end,folder):
                calls.append((list(codes),start,end))
                request=dict(codes=codes,range=[start,end],fields=list(FIELDS),cutoff=CUTOFF)
                out=folder/fingerprint(request)
                out.mkdir()
                return save_json(s,out,'batch',request|dict(plan=request,rows=0))
            with patch('quant_core.early_financial_archive.build_archive',side_effect=fetch):
                q=['2017q4','2018q1']
                old=archives(s,reader,['x','y'],['y'],q,'2018q1')
                self.assertEqual(calls,[(['x','y'],'2016q1','2017q4'),(['x'],'2018q1','2019q4')])
                self.assertEqual(archives(s,reader,['y','x'],['y'],q,'2018q1'),old)
                self.assertEqual(len(calls),2)
                archives(s,reader,['x','z'],['z'],q,'2018q1')
                self.assertEqual(calls[-1],(['z'],'2016q1','2017q4'))
                self.assertEqual(len(calls),3)

    def test_queued_checkpoints_retry_failures_and_publish_without_duplicate_workers(self):
        import json
        staging=PROJECT_ROOT/'.tmp'
        staging.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='ef-',dir=staging) as tmp:
            root=Path(tmp)
            (root/'config').mkdir()
            s=SimpleNamespace(warehouse=root,reports=root/'reports')
            s.reports.mkdir()
            reader=PublicationReader(s)
            policy={'protocol':'synthetic'}
            history=dict(kind='early_history_progress_v1',research_ready=False,history_id='history',
                         plan_fingerprint='fixed',months={})
            origin=save_json(s,s.reports,'start',history)
            base=dict(kind='early_financial_coverage_release_v2',history_id='history',history=origin,
                      history_plan_fingerprint='fixed',implementation=policy,months={})
            anchor=save_json(s,s.reports,'anchor',base)
            (root/'config/early_financial_release_v2.json').write_text(json.dumps(anchor))
            checkpoints=[]
            months={}
            for month in ['2018-01','2018-02']:
                months[month]=dict(state='COMPLETED',core_reference=dict(period=month,manifest={'sha256':month}))
                checkpoints.append(save_json(s,s.reports,month,history|dict(months=dict(months))))
            calls=[]
            good={}
            entered,proceed=Event(),Event()
            def month_fn(core):
                month=core['period']
                calls.append(month)
                if month=='2018-01' and calls.count(month)==1:
                    raise ValueError('synthetic_source_failure')
                if month=='2018-01':
                    entered.set()
                    if not proceed.wait(5):
                        raise AssertionError('consumer test timeout')
                good[month]=dict(status='ok')
            def release(s,ref):
                return save_json(s,s.reports,'release'+str(len(list(s.reports.glob('release*.json')))),
                    base|dict(history=ref,months=dict(good)))
            worker=SimpleNamespace(month=month_fn,code=policy)
            with patch('quant_core.early_financial_live.PROJECT_ROOT',root), \
                    patch('quant_core.early_financial_live.Recovery',return_value=worker), \
                    patch('quant_core.early_financial_live.publish_available',side_effect=release):
                first=consume_available(s,checkpoints[0])
                self.assertEqual(first['state'],'partial')
                failure=reader.json(first['failures']['2018-01'])
                self.assertEqual(failure['reason'],'synthetic_source_failure')
                with ThreadPoolExecutor(max_workers=1) as pool:
                    active=pool.submit(consume_available,s,checkpoints[0])
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(consume_available(s,checkpoints[1])['state'],'queued')
                    proceed.set()
                    self.assertEqual(active.result(timeout=8)['state'],'caught_up')
                report,failures,_=current(reader,anchor)
                self.assertEqual(failures,{})
                self.assertEqual(set(report['months']),set(months))
                self.assertEqual(consume_available(s,checkpoints[0])['state'],'caught_up')
                self.assertEqual(calls,['2018-01','2018-01','2018-02'])
