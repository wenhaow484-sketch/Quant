from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.closing_finance import collect_finance_range, daily_finance
from quant_core.closing_finance_sources import get_caps, reduce_caps, update_filings
from quant_core.forward_finance_inputs import DISCLOSURES, FIELDS
from quant_core.published_experiments import PublicationReader


class ClosingFinanceTests(unittest.TestCase):
    def setUp(self):
        self.code = '000001.SZ'
        self.clock = pd.Timestamp('2026-11-26T07:10:00Z')
        self.periods = [('2025q3','20251020',30),('2025q4','20260310',50),('2026q3','20261020',42)]
        self.reports = pd.DataFrame([[self.code,q,d,0,p,110.] for q,d,p in self.periods],
                                    columns=FIELDS).assign(batch_id='base',received_at=self.clock)
        self.dates = pd.DataFrame([[self.code,pd.Period(q.upper(),freq='Q').end_time.strftime('%Y%m%d'),d,d]
                                   for q,d,_ in self.periods],columns=DISCLOSURES).assign(received_at=self.clock)
        self.anchor = pd.DataFrame([dict(stock_code=self.code,security_id=self.code,
            trade_date=pd.Timestamp('2026-10-30'),report_period=pd.Timestamp('2026-09-30'),
            first_disclosure=pd.Timestamp('2026-10-20'),ordinary_book_cny=93.,
            parent_equity_end_cny=110.,parent_profit_ttm_cny=62.)])
        self.books = pd.DataFrame(columns=['issuer','quarter','csmar_disclosed','csmar_parent','csmar_book'])
        self.books = self.books.astype({'csmar_parent':float,'csmar_book':float,'csmar_disclosed':'datetime64[ns]'})

    def cap(self, day, number):
        return pd.DataFrame([dict(stock_code=self.code,cap_day=pd.Timestamp(day),market_cap=number,
                                  cap_batch='cap',cap_received_at=self.clock)])

    def daily(self,day,reports,cap,failed=None):
        return daily_finance(day,[self.code],self.anchor.set_index('stock_code').security_id,reports,
                             self.dates,self.anchor,self.books,cap,self.clock,failed).iloc[0]

    def test_annual_date_can_be_proved_locally_without_changing_report_evidence(self):
        caps = reduce_caps([self.cap('2026-11-26',100.)])
        annual = self.dates.loc[self.dates.end_date.eq('20251231')].copy()
        self.books.loc[0] = ['000001','2025q4',pd.Timestamp('2026-03-10'),110.,93.]
        self.assertEqual(self.daily('2026-11-26',self.reports,caps).ep_state,'verified_parent_ttm')
        self.dates = self.dates.loc[self.dates.end_date.ne('20251231')]
        # A same-day first-quarter announcement is a different filing.
        self.dates = pd.concat([self.dates,annual.assign(end_date='20260331')])
        result = self.daily('2026-11-26',self.reports,caps)
        self.assertEqual((result.ep,result.bp,result.ep_state),(.62,.93,'verified_parent_ttm_csmar_annual_date'))
        self.assertEqual(result.ep_annual_csmar_date,pd.Timestamp('2026-03-10'))
        self.assertFalse(self.dates.end_date.eq('20251231').any())
        revised = self.reports.iloc[[1]].assign(date='20261125',if_adjusted=1)
        revised[FIELDS[-2]] = 55.
        self.assertTrue(pd.isna(self.daily('2026-11-26',pd.concat([self.reports,revised]),caps).ep))
        failed = self.daily('2026-11-26',self.reports,caps,{self.code:'disclosures_unavailable'})
        self.assertTrue(pd.isna(failed.ep))
        self.books.loc[0,'csmar_disclosed'] = pd.Timestamp('2026-03-11')
        self.assertTrue(pd.isna(self.daily('2026-11-26',self.reports,caps).ep))
        self.books.loc[0,'csmar_disclosed'] = pd.Timestamp('2026-03-10')
        self.dates = pd.concat([self.dates,annual.assign(actual_disclosure_date='20260311')])
        self.assertTrue(pd.isna(self.daily('2026-11-26',self.reports,caps).ep))

    def test_current_annual_proof_respects_identity_and_begins_after_publication(self):
        self.dates = self.dates.iloc[:0]
        self.books.loc[0] = ['000001','2025q4',pd.Timestamp('2026-03-10'),110.,93.]
        reports = self.reports.loc[self.reports.quarter.eq('2025q4')]
        caps = reduce_caps([self.cap('2026-03-10',100.),self.cap('2026-03-11',100.)])
        self.assertTrue(pd.isna(self.daily('2026-03-10',reports,caps).ep))
        tomorrow = self.daily('2026-03-11',reports,caps)
        self.assertEqual(tomorrow.ep,.5)
        self.assertTrue(pd.isna(tomorrow.bp))
        self.anchor['security_id'] = self.code + '@20260201'
        self.assertTrue(pd.isna(self.daily('2026-03-11',reports,caps).ep))

    def test_daily_pit_versions_receipts_and_fresh_denominators(self):
        caps = reduce_caps([self.cap('2026-11-24',100.),self.cap('2026-11-25',200.)])
        correction = self.reports.iloc[[-1]].copy()
        correction['date'], correction['if_adjusted'], correction[FIELDS[-2]] = '20261125',1,45.
        reports = pd.concat([self.reports,correction])
        self.assertEqual(self.daily('2026-11-24',reports,caps).ep,.62)
        day = self.daily('2026-11-25',reports,caps)
        self.assertEqual((day.ep,day.bp,day.finance_status),(.31,.465,'complete'))
        self.assertEqual(day.filings_received_at,self.clock)
        later = self.daily('2026-11-26',reports,caps)
        self.assertTrue(later.finance_checked)
        self.assertEqual(later.ep_state,'component_missing_or_revised')
        self.assertTrue(pd.isna(later.ep) and pd.isna(later.bp) and pd.isna(later.market_cap_cny))
        stale = self.daily('2027-09-30',self.reports,caps)
        self.assertTrue(pd.isna(stale.parent_profit_ttm_cny))

    def test_unchecked_stock_and_conflicting_market_cap_remain_distinguishable(self):
        cap = reduce_caps([self.cap('2026-11-25',99.),self.cap('2026-11-25',100.)])
        day = self.daily('2026-11-25',self.reports,cap)
        self.assertEqual((day.market_cap_reason,day.finance_status),('conflict','partial'))
        self.assertTrue(day.finance_checked)
        day = self.daily('2026-11-25',self.reports,cap,{self.code:'network_or_timeout'})
        self.assertFalse(day.finance_checked)
        self.assertEqual((day.finance_check_reason,day.ep_state),('network_or_timeout','source_check_pending'))
        self.assertTrue(pd.isna(day.ordinary_book_cny))

    def test_only_changed_versions_refetch_money_and_failed_batches_keep_originals(self):
        other = '000002.SZ'
        old = pd.concat([self.reports,self.reports.assign(symbol=other)])
        old_dates = pd.concat([self.dates,self.dates.assign(symbol=other)])
        added = self.reports.iloc[[-1]].assign(date='20261125',if_adjusted=1)
        current = pd.concat([old,added])[FIELDS]
        requests = []

        def fetch(_,reader,tasks,**kwargs):
            requests.extend(tasks)
            rows = []
            for t in tasks:
                values = {'task':t, 'fetched_at':str(self.clock),'record':{'batch_id':t['id']}}
                if t['id'].startswith('amounts'):
                    rows.append(dict(**values,status='ERROR',category='network_or_timeout'))
                else:
                    rows.append(dict(**values,status='OK'))
            return {'path':'checked','sha256':'hash'}, rows

        def raw(reader,row):
            return (current if row['task']['method']=='get_fina_reports' else old_dates[DISCLOSURES]).copy()

        with patch('quant_core.closing_finance_sources.fetch',side_effect=fetch), \
             patch('quant_core.closing_finance_sources.checked_raw',side_effect=raw):
            reports, _, _, changed, failed = update_filings(None,None,'2026-11-26',
                                                      {self.code,other},old,old_dates)
        self.assertEqual(len(reports),len(old))
        amount_requests = [t for t in requests if t['id'].startswith('amounts')]
        self.assertEqual((changed, amount_requests[0]['params']['symbol']),(1,[self.code]))
        self.assertEqual(failed,{self.code:'report_amounts_network_or_timeout'})

    def test_one_disappearing_edition_and_silent_profit_rewrite_do_not_erase_verified_book(self):
        other = '000002.SZ'
        old = pd.concat([self.reports,self.reports.assign(symbol=other)])
        dates = pd.concat([self.dates,self.dates.assign(symbol=other)])
        revised = old.loc[~(old.symbol.eq(other) & old.quarter.eq('2025q4')),FIELDS].copy()
        revised.loc[revised.symbol.eq(self.code) & revised.quarter.eq('2026q3'),FIELDS[-2]] = 43.

        def fetch(settings,reader,tasks,**kwargs):
            return None, [dict(task=t,status='OK',record={'batch_id':t['id']},fetched_at=str(self.clock)) for t in tasks]
        def raw(reader,row):
            t = row['task']
            frame = revised if t['method']=='get_fina_reports' else dates[DISCLOSURES]
            return frame.loc[frame.symbol.isin(t['params']['symbol'])]
        with patch('quant_core.closing_finance_sources.fetch',side_effect=fetch), \
             patch('quant_core.closing_finance_sources.checked_raw',side_effect=raw):
            reports, _, _, changed, failed = update_filings(None,None,'2026-11-26',{self.code,other},old,dates)
        self.assertEqual((changed,failed),(2,{other:'previously_observed_version_withdrawn_on_recheck'}))
        self.assertEqual(len(reports.loc[reports.symbol.eq(other)]),3)
        cap = reduce_caps([self.cap('2026-11-26',100.)])
        result = self.daily('2026-11-26',reports,cap)
        self.assertEqual((result.ep_state,result.finance_checked,result.bp),
                         ('amount_changed_without_version_evidence',False,.93))
        self.assertTrue(pd.isna(result.ep))

    def test_recheck_only_missing_cap_codes_until_two_later_receipt_days(self):
        from quant_core.style_cap_sources import request
        day = '2026-11-20'
        other = '000002.SZ'
        pools = {day:[self.code,other]}
        refs = {s:dict(path=s,sha256=s) for s in ('first','second','new')}
        receipts = {}
        def row(task, received, raw):
            return dict(task=task,fetched_at=received,record={'batch_id':task['id']},
                        status='EMPTY' if raw.empty else 'OK',raw=raw)
        old_frame = pd.DataFrame([dict(date='20261120',symbol=self.code,market_cap=100.)])
        old = row(request('cap_0_0',pools[day],day,day),'2026-11-21T01:00:00Z',old_frame)
        receipts['first'] = [old]
        missing = row(request('cap_0_0',[other],day,day),'2026-11-22T01:00:00Z',old_frame.iloc[:0])
        receipts['second'] = [missing]
        reader = SimpleNamespace(json=lambda ref: {'results':receipts[ref['path']]})
        with patch('quant_core.closing_finance_sources.checked_raw',side_effect=lambda _,r:r['raw']), \
             patch('quant_core.closing_finance_sources.fetch',return_value=(None,[])) as fetch:
            got,_,_ = get_caps(None,reader,pools,[],[refs['first']])
            self.assertEqual(got.stock_code.tolist(),[self.code])
            self.assertEqual([t['params']['symbol'] for t in fetch.call_args.args[2]],[[other],[other]])
            got,_,_ = get_caps(None,reader,pools,[],[refs['first'],refs['second']])
            self.assertEqual(fetch.call_args.args[2],[])
            self.assertEqual(got.set_index('stock_code').loc[other,'market_cap_reason'],'absent_after_two_later_checks')

    def test_frozen_finance_can_be_published_while_new_cap_remains_pending(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(warehouse=root,reports=root/'reports')
            days = ['2026-11-24','2026-11-25']
            pools = {d:[self.code] for d in days}
            cap = reduce_caps([self.cap(days[0],100.)])
            fake_seed = (days[-1], {self.code}, self.reports, self.dates, None)
            with patch('quant_core.closing_finance._reviews',return_value=[]), \
                 patch('quant_core.closing_finance._book_sources',return_value=(self.anchor,self.books,{})), \
                 patch('quant_core.closing_finance._load_ledger',return_value=fake_seed), \
                 patch('quant_core.closing_finance.update_filings') as fresh, \
                 patch('quant_core.closing_finance.get_caps',return_value=(cap,[],dict.fromkeys(days,set()))):
                got = collect_finance_range(settings,pools)
            fresh.assert_not_called()
            self.assertFalse(got[days[0]][1]['retry_pending'])
            self.assertTrue(got[days[-1]][1]['retry_pending'])
            self.assertTrue(got[days[-1]][0].finance_checked.all())
            source = PublicationReader(settings).json(got[days[0]][1]['source'])
            self.assertEqual((source['through'],source['codes']),(days[-1],[self.code]))
