"""Offline coverage and CLI checks for scheduled native minute completion."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import minute_acceptance as acceptance
from quant_core.minute_source import FIELDS, METHODS


DAY = '2026-12-02'


class MinuteAcceptanceTests(unittest.TestCase):
    def inspect(self, quality, *, units=True, wrong_code=False, mixed=False):
        roster = pd.DataFrame(dict(stock_code=['A','B'], security_id=['ID-A','ID-B'], is_suspended=[False,True]))
        rows = []
        stats = {}
        for adjustment in METHODS:
            status = quality if adjustment == 'post' else 'accepted'
            rows.extend([dict(stock_code='Z' if wrong_code else 'A',security_id='ID-A',is_suspended=False,
                trade_date=DAY,version='version',adjustment=adjustment,status=status,n=240,
                shares_verified=units,cny_verified=True), dict(stock_code='B',security_id='ID-B',is_suspended=True,
                trade_date=DAY,version='version',adjustment=adjustment,status='suspended_no_rows',n=0,
                shares_verified=False,cny_verified=False)])
            n = int(status == 'accepted')
            stats[adjustment] = dict(coverage={status:1,'suspended_no_rows':1},rows=n*240,
                expected=2,securities=n,shares_verified=int(units),cny_verified=1)
        raw = {adj: [adj] for adj in METHODS}
        inputs = dict(raw=raw, opening_review={'preferred_codes':['A']} if mixed else {})
        manifest = dict(trade_date=DAY,version='version',inputs=inputs,statistics=stats,files={'coverage':'coverage'})
        def evidence(ref):
            if ref == 'ref':
                return manifest
            return dict(method=METHODS[ref],params=dict(start_date='20261202',end_date='20261202',fields=FIELDS))
        with (patch.object(acceptance.minute_catalog,'partitions',return_value=[dict(ref='ref',version='version')]),
              patch.object(acceptance,'PublicationReader') as reader,
              patch.object(acceptance.data_api,'read_pinned_parquet',return_value=pd.DataFrame(rows)),
              patch.object(acceptance,'verify_files') as verify):
            reader.return_value.json.side_effect = evidence
            result = acceptance.inspect_day(None,DAY,roster)
            self.assertEqual(verify.called,result['complete'])
            return result

    def test_published_is_distinct_from_checked_stocks_and_units(self):
        self.assertTrue(self.inspect('accepted')['complete'])
        for result in (self.inspect('incomplete_session'),self.inspect('accepted',units=False),
                       self.inspect('accepted',wrong_code=True),self.inspect('accepted',mixed=True)):
            self.assertTrue(result['published'])
            self.assertFalse(result['complete'])
        with patch.object(acceptance.minute_catalog,'partitions',return_value=[]):
            self.assertEqual(acceptance.inspect_day(None,DAY,[1])['issues'],['missing_partition'])

    def test_healthy_days_skipped_in_three_day_job_and_cli_exit_reflects_readback(self):
        days = ['2026-11-30','2026-12-01',DAY]
        report = dict(complete=True,published=True,adjustments={},issues=[])
        absent = dict(complete=False,published=False,adjustments={},issues=['missing_partition'])
        with (patch.object(acceptance,'build_plan',return_value={'days':dict.fromkeys(days)}),
              patch.object(acceptance,'day_reference',return_value=[1]),
              patch.object(acceptance,'inspect_day',side_effect=[report,absent,absent,report,absent]),
              patch('quant_core.minute_job.run',return_value={'phase':'finished'}) as run):
            result=acceptance.strict_run(None,days[0],DAY,512)
        self.assertEqual(result['pending_days'],[days[1]])
        self.assertEqual(result['published_days'],2)
        self.assertEqual([c.args[1] for c in run.call_args_list],[DAY,days[1]])
        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'scripts'),*sys.path]):
            import minute_bars
        for complete,exit_code in [(False,2),(True,0)]:
            args=['minute_bars.py','run','--from',days[0],'--through',DAY,'--write','--require-complete']
            with (patch.object(sys,'argv',args), patch.object(minute_bars,'load_settings'),
                  patch.object(acceptance,'strict_run',return_value=result|{'complete':complete}),
                  redirect_stdout(StringIO()) as out):
                self.assertEqual(minute_bars.main(),exit_code)
                self.assertEqual(json.loads(out.getvalue())['complete'],complete)
