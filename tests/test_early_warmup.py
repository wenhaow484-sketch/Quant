import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from quant_core.early_monthly_acceptance import label_months, required_window
from quant_core.early_warmup import EDGE, PERIOD, TARGETS, current_warmup, register_warmup, warmup_seam_path
from quant_core.market_factor_store import sync_market, update_pointer, write_object
from quant_core.market_month_comparison import warmup_comparison
from quant_core.market_seam_audit import KIND as AUDIT_KIND, _history
from quant_core.market_seams import read_index
from quant_core.published_experiments import PublicationReader


class EarlyWarmupTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1]/'.tmp'
        scratch.mkdir(exist_ok=True)
        temp = TemporaryDirectory(prefix='wu',dir=scratch)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.settings = SimpleNamespace(data_root=root,warehouse=root,reports=root/'reports')
        self.reader = PublicationReader(self.settings)
        self.plan = self.save({'start':TARGETS[0]})
        (root/'config').mkdir()
        (root/'config'/'early_history_release_v1.json').write_text(json.dumps({'plan':self.plan}),encoding='utf8')
        self.core = {'period':PERIOD, 'publication_id':'dec'}

    def save(self, payload):
        return write_object(self.settings,self.settings.reports/'fixtures',payload)

    def test_registration_binds_price_plan_and_fixed_baseline_once(self):
        units = {'verified':True}
        calendar = pd.DatetimeIndex(['2011-12-30'])
        price = self.save(dict(period=PERIOD,calendar_reference='calendar',unit_contract=units,
                               fingerprint='plan',calendar=['20111230']))
        selection = self.save({'base_core':self.core})
        before = self.save(dict(kind='market_factor_history_v1',sources={'early_plan':self.plan},
                                months={month:{} for month in TARGETS}))
        data = dict(universe=pd.DataFrame({'trade_date':calendar}),post_open=pd.DataFrame({'open_post_verified':[True]}))
        report = dict(base_core=self.core,coverage_complete=True,expected_security_days=1,verified_open_rows=1)
        with ExitStack() as stack:
            def stub(name,**kwargs):
                return stack.enter_context(patch('quant_core.early_warmup.'+name,**kwargs))
            stub('PROJECT_ROOT',new=self.settings.warehouse)
            stub('read_open_core',return_value=(data,report,{}))
            stub('combined_calendar',return_value=calendar)
            validate = stub('validate_core_evidence',return_value=dict(unit_contract=units,plan_fingerprint='different'))
            with self.assertRaisesRegex(ValueError,'unaccepted_early_warmup_source'):
                register_warmup(self.settings,self.core,price,selection,baseline=before)
            validate.return_value['plan_fingerprint'] = 'plan'
            ref = register_warmup(self.settings,self.core,price,selection,baseline=before)
            self.assertEqual(register_warmup(self.settings,self.core,price,selection),ref)
        saved, body = current_warmup(self.reader,self.plan)
        self.assertEqual((saved,body['baseline'],body['month']['base_core']), (ref,before,self.core))

    def test_seam_does_not_enter_primary_history_index(self):
        context = self.save({'month':PERIOD})
        edge = self.save({'left':PERIOD,'right':TARGETS[0],'plan':self.plan,'warmup':context})
        path = warmup_seam_path(self.settings)
        path.parent.mkdir()
        update_pointer(path,edge)
        self.assertEqual(read_index(self.reader,self.plan)['seams'],{})
        self.assertEqual(read_index(self.reader,self.plan,warmup=context)['seams'],{EDGE:edge})
        with self.assertRaisesRegex(ValueError,'warmup_seam_version'):
            read_index(self.reader,self.plan,warmup={'wrong':'source'})

    def test_warmup_publishes_only_as_context_and_satisfies_both_label_windows(self):
        sessions = {PERIOD:22,TARGETS[0]:15,TARGETS[1]:21,'2012-03':22}
        def publish(reader,folder,period,sources,proofs,transition,implementation,calendars,built):
            if period!=PERIOD:
                self.assertIn(PERIOD,built)
            return {'calendar':calendars[period][0]}
        core = {p:{'coverage_complete':True} for p in sessions}
        with (patch('quant_core.market_factor_store.history_sources',return_value=(core,{},None,{})),
              patch('quant_core.market_factor_store.calendar_for',
                    side_effect=lambda reader,p,_:(list(range(sessions[p])),None)),
              patch('quant_core.market_factor_store.publish_month',side_effect=publish)):
            release = self.reader.json(sync_market(self.settings))
        self.assertNotIn(PERIOD,release['periods'])
        self.assertNotIn(PERIOD,release['core_months'])
        self.assertNotIn(PERIOD,release['months'])
        parts = release['months'] | release['context_months']
        for period in TARGETS:
            window,reason = required_window(period,parts,core)
            self.assertIsNone(reason)
            self.assertEqual(window[0],PERIOD)
            self.assertEqual(_history(release,period)[0],PERIOD)

    def test_label_completion_requires_warmup_bound_receipt(self):
        warmup = self.save({'period':PERIOD})
        wrong = self.save({'period':TARGETS[0]})
        correct = self.save({'period':TARGETS[1],'warmup':warmup})
        official = self.save({'months':{p:{'state':'COMPLETED'} for p in (*TARGETS,'2012-03')}})
        sources = dict(warmup=warmup,windows=dict(zip(TARGETS,(wrong,correct),strict=True)),labels=official)
        self.assertEqual(label_months(sources,self.reader),{TARGETS[1],'2012-03'})

    def test_warmup_comparison_keeps_februarys_existing_incoming_proof(self):
        period = TARGETS[1]
        original = dict(period=period,source={'base_core':'feb'},calendar=['2012-02-01'],
                        data={'sha256':'before'},proofs=['existing'])
        baseline = self.save({'months':{period:original}})
        context = self.save(dict(kind='early_history_warmup_v1',plan=self.plan,period=PERIOD,baseline=baseline,
                                 month=dict(base_core=self.core,coverage_complete=True,security_days=1),
                                 research_ready=False))
        part = original | {'data':{'sha256':'after'}}
        market = dict(months={period:part},sources=dict(early_plan=self.plan,warmup=context,warmup_seam='seam'))
        ref = self.save(market)
        report = dict(kind=AUDIT_KIND,passed=True,period=period,baseline=baseline,original_data=original['data'],
                      target_data=part['data'],sources={PERIOD:{'core':self.core}})
        result = self.save(report)
        self.assertIsNone(warmup_comparison(self.reader,ref,market,period))
        with patch('quant_core.market_month_comparison.audit',return_value={period:result}) as audit:
            self.assertEqual(warmup_comparison(self.reader,ref,market,period,publish=True),(result,report))
            self.assertIsNone(warmup_comparison(self.reader,ref,market,period,publish=True))
            audit.assert_called_once_with(self.settings,baseline,ref,[period])
        self.assertEqual(warmup_comparison(self.reader,ref,market,period),(result,report))
