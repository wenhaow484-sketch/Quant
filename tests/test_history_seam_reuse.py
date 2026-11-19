"""An independent market certificate may satisfy only its original pending job."""
from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import patch

import duckdb

from quant_core.bulk_month import fingerprint
from quant_core.history_runner import HistoryStore
from quant_core.history_seam_reuse import adopt_pending, reuse_market_seams


class HistorySeamReuseTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.store = object.__new__(HistoryStore)
        self.store.con = self.con
        self.con.execute('CREATE TABLE history_jobs(job_id VARCHAR, state VARCHAR, payload VARCHAR, reason VARCHAR)')
        self.con.execute('CREATE TABLE history_months(period VARCHAR, selection VARCHAR)')
        self.con.execute('CREATE TABLE history_calendars(year VARCHAR PRIMARY KEY, reference_json VARCHAR)')
        self.con.execute('CREATE TABLE history_events(created_at VARCHAR, event_json VARCHAR)')
        self.store.bind_calendar('2019', 'year-calendar')
        self.job = 'bridge:2019-06:2019-07'
        self.con.executemany("INSERT INTO history_jobs VALUES (?,?, '{}',NULL)", [
            ('month:2019-06','COMPLETED'), ('month:2019-07','REUSED'), (self.job,'PENDING')])
        self.con.executemany('INSERT INTO history_months VALUES (?,?)',[
            ('2019-06','{"core_reference":"june"}'), ('2019-07','{"core_reference":"july","price_plan":"prices"}')])
        self.proof = dict(periods=['2019-06','2019-07'], cores=['june','july'], price_plan='prices',
                          calendar_versions={fingerprint('year-calendar')},
                          payload=dict(bridge_result=True,report_reference='close',independent_seam='seam',plan='bridge'))

    def test_reuse_has_an_audit_event_and_preserves_prior_runs(self):
        receipts = {self.job:self.proof}
        self.assertEqual(adopt_pending(self.store,receipts), [self.job])
        self.assertEqual(self.store.jobs()[self.job], dict(state='REUSED',payload=self.proof['payload'],reason=None))
        self.assertEqual(adopt_pending(self.store,receipts), [])
        self.assertEqual(self.con.execute('SELECT count(*) FROM history_events').fetchone(), (1,))
        self.store.set_job(self.job,'PAUSED',{'prior':'failed'},'price_conflict')
        self.assertEqual(adopt_pending(self.store,receipts), [])
        self.assertEqual(self.store.jobs()[self.job]['reason'], 'price_conflict')

    def test_changed_core_or_calendar_cannot_satisfy_job(self):
        for change in ({'cores':['june','new-july']},{'calendar_versions':{'different'}},{'price_plan':'other'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                adopt_pending(self.store,{self.job:self.proof | change})
        self.assertEqual(self.store.jobs()[self.job]['state'], 'PENDING')

    def test_mismatch_rolls_back_prior_job_and_event_in_same_batch(self):
        receipts = {self.job:self.proof, 'bridge:other:month':self.proof}
        with (patch('quant_core.history_seam_reuse.history_catalog', return_value=Path(__file__)),
              patch('quant_core.history_seam_reuse.open_history', return_value=nullcontext(self.store)),
              self.assertRaises(ValueError)):
            reuse_market_seams(None, None, receipts)
        self.assertEqual(self.store.jobs()[self.job]['state'], 'PENDING')
        self.assertEqual(self.con.execute('SELECT count(*) FROM history_events').fetchone(), (0,))
