"""Opt-in real frozen sources plus bounded Streamlit interactions; no training/network."""
import os
from pathlib import Path
from unittest import TestCase,skipUnless
from unittest.mock import patch

from quant_core.config import load_settings
from quant_core.published_experiments import PublishedStudy,research_sources
from quant_core.research_workflow import WorkflowStore

APP=str(Path(__file__).resolve().parents[1]/'ui/app.py')


@skipUnless(os.getenv('QUANT_WORKFLOW_REAL_TEST')=='1','opt-in real frozen workflow acceptance')
class RealWorkflowTests(TestCase):
    def test_both_schemas_all_cells_and_phases_read_only(self):
        settings=load_settings()
        with patch('socket.socket.connect',side_effect=AssertionError('no network')), \
             patch('socket.socket.connect_ex',side_effect=AssertionError('no network')):
            for name,source in research_sources().items():
                study=PublishedStudy(settings,source['comparison'])
                self.assertEqual(len(study.cells),4)
                phases=study.table('phase_metrics',limit=1000)
                for cell,info in study.cells.items():
                    self.assertEqual(info['algorithm'],'XGBoost')
                    self.assertEqual(set(phases.loc[phases.model.eq(cell),'phase']),set(range(21)))
                    nav=study.table('nav',cell=cell,phase=0,limit=6000)
                    last=nav.iloc[-1]
                    holdings=study.table('holdings',cell=cell,phase=0,start=last.date,end=last.date,limit=100)
                    self.assertAlmostEqual(last.equity,last.cash+holdings.value.sum(),places=6)
                    for kind in ('orders','trade_attribution'):
                        self.assertLessEqual(len(study.table(kind,cell=cell,phase=0,limit=100)),100)
                self.assertFalse(study.prediction_deltas().empty)
                self.assertEqual(len(study.diagnostic_inputs()[0]),70)
                self.assertEqual(study.factor_sources('realized_vol_20')['comparison'],study.reference)

    def test_four_pages_do_not_initialize_jobs_or_legacy_catalog(self):
        from streamlit.testing.v1 import AppTest
        from ui.report_layout import PAGES
        forbidden=AssertionError('read-only view attempted a write, query of retired catalog or diagnostic launch')
        with patch('ui.workspace.Workspace',side_effect=forbidden), \
             patch('ui.data.Catalog',side_effect=forbidden), \
             patch.object(WorkflowStore,'connection',side_effect=forbidden), \
             patch('quant_core.workbench_quality.build',side_effect=forbidden):
            app=AppTest.from_file(APP,default_timeout=60).run()
            self.assertEqual(app.radio(key='workbench_page').value,PAGES[0])
            self.assertEqual(tuple(app.radio(key='workbench_page').options),PAGES)
            for name in PAGES:
                app.radio(key='workbench_page').set_value(name).run()
                self.assertFalse(app.error or app.exception)
                self.assertFalse(app.button or app.get('form'))

    def test_frozen_model_and_phase_selection(self):
        from streamlit.testing.v1 import AppTest
        from ui.report_sources import Archive
        app=AppTest.from_file(APP,default_timeout=60).run()
        app.radio(key='workbench_page').set_value('模型研究').run()
        app.selectbox(key='single_factor').set_value('bp').run()
        from ui.report_sources import current_finance_version
        self.assertTrue(any(current_finance_version().upper()+' 尚无' in x.value for x in app.info))
        app.selectbox(key='model_archive').set_value('quarterly_v1').run()
        self.assertFalse(app.error or app.exception)
        sources=Archive(load_settings(),'quarterly_v1')
        self.assertEqual(set(sources.model_results('diagnostic').model),set(sources.cells))
        app.radio(key='workbench_page').set_value('历史回测').run()
        app.selectbox(key='account_phase').set_value(20).run()
        app.selectbox(key='account_benchmark').set_value('关闭').run()
        self.assertEqual(app.selectbox(key='account_phase').value,20)
        self.assertFalse(app.error or app.exception)

    def test_one_registration_reaches_both_pages_and_hash_failure_is_visible(self):
        from dataclasses import replace
        import json
        from streamlit.testing.v1 import AppTest
        from quant_core.workbench_factors import active_factors
        from ui.report_sources import local_json

        factors=active_factors()
        extra=replace(factors[0],key='synthetic_factor',name='合成核验因子')
        with patch('ui.report_sources.active_factors',return_value=(*factors,extra)):
            app=AppTest.from_file(APP,default_timeout=60).run()
            rows=json.loads(app.get('bidi_component')[0].proto.json)['rows']
            self.assertEqual(len(rows),14)
            self.assertEqual(rows[-1]['cells'],[None]*70)
            app.radio(key='workbench_page').set_value('因子库').run()
            cards=''.join(item.proto.body for item in app.get('html'))
            self.assertEqual(cards.count('class="factor-card"'),14)
            self.assertIn('合成核验因子',cards)

        from ui.report_sources import current_finance_version
        release_file='ml_complete_release_v9.json' if current_finance_version()=='v9' else 'ml_disclosure_release_v8.json'
        def damaged_pin(name):
            value=local_json(name)
            return dict(value,quality=dict(value['quality'],sha256='0'*64)) if name.endswith(release_file) else value
        with patch('ui.report_sources.local_json',side_effect=damaged_pin):
            app=AppTest.from_file(APP,default_timeout=60).run()
            self.assertTrue(any('来源待核' in x.value for x in app.warning))
            data=json.loads(app.get('bidi_component')[0].proto.json)
            self.assertIn('哈希',data['issues']['2021-01'])
            self.assertIsNone(data['rows'][0]['valid'])
