import json
import time
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from quant_core.config import PROJECT_ROOT
from quant_core.early_history_live import check_window_sources
from quant_core.early_monthly_acceptance import accept_one, required_window, run_once
from quant_core.early_window import validate_window_statistics, verified_edge


class MonthlyAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.days = dict(zip(('2017-06','2017-07','2017-08','2017-09','2017-10'),(19,19,23,20,21),strict=True))
        self.parts = {p:dict(period=p,calendar=list(range(n)),proofs=[]) for p,n in self.days.items()}
        self.core = {p:dict(coverage_complete=True,base_core=p+'base',open_selection=p+'open',
                            price_plan=p+'prices',security_days=10) for p in self.days}
        self.plan_ref = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())['plan']
        self.plan = dict(tasks=[dict(period=p,kind='month') for p in self.days])

    def test_market_sessions_require_both_complete_sides_including_second_neighbor(self):
        period = '2017-08'
        self.assertEqual(required_window(period,self.parts,self.core),(list(self.days),None))
        self.core['2017-10']['coverage_complete'] = False
        self.assertEqual(required_window(period,self.parts,self.core),([],'waiting_for_Core_2017-10'))
        del self.parts['2017-07']
        self.assertEqual(required_window(period,self.parts,self.core),([],'waiting_for_Core_2017-07'))

    def test_receipts_precede_labels_and_registered_window_is_not_repeated(self):
        sources = dict(early_plan=self.plan_ref,windows={'2017-09':'already-verified'},labels=None)
        market = {'sources':sources,'months':self.parts}
        ref = dict(sha256='market')
        seams = {a+':'+b:'seam' for a,b in zip(self.days,list(self.days)[1:])}
        missing = '2017-07:2017-08'
        del seams[missing]
        receipt = dict(outcomes={missing:dict(state='published',seam='verified')})
        reader = SimpleNamespace(json=lambda v:self.plan if v==self.plan_ref else receipt)
        state = dict(failures={})
        self.plan['tasks'].append(dict(period='2017-11',kind='month'))
        with ExitStack() as stack:
            def stub(name,**kwargs):
                return stack.enter_context(patch('quant_core.early_monthly_acceptance.'+name,**kwargs))
            stub('market_batch',return_value=(reader,ref,market,self.core))
            stub('load_live',return_value={'refs':sources,'open':{'monthly':self.core|{'2017-11':{}}}})
            stub('read_index',return_value={'seams':seams})
            capture = stub('remember_before')
            collect = stub('collect',return_value='batch')
            stub('compare_observed',return_value=None)
            publish = stub('publish_window',return_value='window')
            register = stub('register_window')
            self.assertEqual(accept_one(None,state),'progress')
            self.assertEqual(state['pending_market'],['2017-11'])
            self.assertEqual(state['missing_core'],[])
            self.assertNotIn('2017-07',state['missing_edges'])
            self.assertIn('2017-08',state['ready_labels'])
            collect.assert_called_once_with(None,'market','2017-07')
            capture.assert_called_once_with(reader,ref,'2017-08')
            publish.assert_not_called()
            state['failures']['seam:2017-07'] = {'retry_at':time.time()+300}
            self.assertEqual(accept_one(None,state),'waiting')
            self.assertIn(missing,state['waiting_labels']['2017-08'])
            seams[missing] = 'verified'
            self.assertEqual(accept_one(None,state),'progress')
            publish.assert_called_once_with(None,'2017-08',verified_seams=seams)
            register.assert_called_once_with(None,self.plan,'window')
            self.assertIn('2017-08',state['labels'])
            self.assertNotIn('2017-08',state['ready_labels'])
            sources['windows']['2017-08'] = 'window'
            self.assertEqual(accept_one(None,state),'waiting')
            publish.assert_called_once()

    def test_label_counts_and_merge_reject_incomplete_or_changed_inputs(self):
        counts = dict(rows=10,valid=8,missing=2,status_counts=dict(ok_post_open_price_return=8,entry_suspended=2))
        stats = {h:deepcopy(counts) for h in ('5','10','20')}
        old = dict(plan='plan',monthly=deepcopy(self.core))
        window = dict(kind='early_open_window_v1',opened='old',period='2017-08',months=list(self.days),
                      statistics=stats,research_ready=False,rows=10,labels='selection')
        quality = dict(source_versions=[dict(period=p,selection=p+'open') for p in self.days],
                       window_plan=dict(calendar_complete=True,required_months=list(self.days)),rows=10,
                       target_period='2017-08',horizon_statistics=stats,structural_pass=True,research_ready=False)
        records = dict(old=old,selection=dict(quality='quality',research_ready=False),quality=quality)
        reader = SimpleNamespace(json=records.__getitem__)
        newer = dict(plan='plan',monthly=self.core|{'2017-11':{'coverage_complete':True}})
        check_window_sources(reader,window,newer)
        quality['window_plan']['calendar_complete'] = False
        with self.assertRaisesRegex(ValueError,'label_partition'):
            check_window_sources(reader,window,newer)
        quality['window_plan']['calendar_complete'] = True
        newer['monthly']['2017-07']['open_selection'] = 'another-version'
        with self.assertRaisesRegex(ValueError,'Core_changed'):
            check_window_sources(reader,window,newer)
        stats['20']['status_counts'] = dict(ok_post_open_price_return=8,calendar_right_boundary=2)
        with self.assertRaisesRegex(ValueError,'incomplete_early_label_evidence'):
            validate_window_statistics(stats,10)
        with self.assertRaisesRegex(ValueError,'horizons'):
            validate_window_statistics({'5':counts},10)

    def test_seed_uses_only_cached_quotes(self):
        with (patch('quant_core.early_window.make_union_bridge',return_value=dict(tasks=['missing'])),
              patch('quant_core.early_window.UnionBridgeSession') as session):
            with self.assertRaisesRegex(ValueError,'seed_boundary'):
                verified_edge(None,Mock(),self.core,'2017-07','2017-08',[],[],{},cached_only=True)
            session.assert_not_called()

    def test_failed_step_is_durable_and_other_work_survives_restart(self):
        def failure(settings,state):
            state['job'] = 'labels:2017-08'
            raise ValueError('incomplete receipt')

        def success(job):
            def accept(settings,state):
                state['job'] = job
                return 'progress'
            return accept

        with TemporaryDirectory() as temp:
            settings = SimpleNamespace(warehouse=Path(temp),reports=Path(temp)/'reports')
            with patch('quant_core.early_monthly_acceptance.accept_one',side_effect=failure):
                first = run_once(settings)
            retry = first['failures']['labels:2017-08']
            self.assertGreater(retry['retry_at'],time.time())
            evidence = json.loads((settings.warehouse/retry['receipt']['path']).read_bytes())
            self.assertEqual((first['state'],evidence['reason']),('retry','incomplete receipt'))
            with patch('quant_core.early_monthly_acceptance.accept_one',side_effect=success('seam:2017-09')):
                self.assertEqual(run_once(settings)['failures'],first['failures'])
            with patch('quant_core.early_monthly_acceptance.accept_one',side_effect=success('labels:2017-08')):
                self.assertEqual(run_once(settings)['failures'],{})
