"""Opt-in real frozen sources plus bounded Streamlit interactions; no training/network."""
from datetime import date
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
from unittest import TestCase,skipUnless
from unittest.mock import patch

import pandas as pd

from quant_core.config import load_settings
from quant_core.published_experiments import PublishedStudy,research_sources
from quant_core.research_workflow import WorkflowStore
from ui.workspace import Workspace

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

    def test_independent_pages_do_not_require_legacy_catalog(self):
        from streamlit.testing.v1 import AppTest
        from ui.components import WORKFLOW_PAGES
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); settings=load_settings();store=WorkflowStore(root,settings.data_root)
            workspace=Workspace(root,settings.data_root)
            with patch('ui.workflow_page.WorkflowStore',return_value=store),patch('ui.workspace.Workspace',return_value=workspace), \
                 patch('ui.data.Catalog',side_effect=AssertionError('legacy catalog must not load')):
                app=AppTest.from_file(APP,default_timeout=120)
                app.session_state['research_context']={'page':WORKFLOW_PAGES[0]}
                app.run();self.assertFalse(app.error or app.exception)
                app.radio(key='widget_page').set_value(WORKFLOW_PAGES[1]).run()
                self.assertFalse(app.error or app.exception)
                self.assertFalse(store.jobs())
            with patch('ui.workspace.Workspace',return_value=workspace),patch('ui.data.Catalog',return_value=SimpleNamespace(models={})):
                app=AppTest.from_file(APP,default_timeout=60)
                app.session_state['research_context']={'page':'研究记录与实验管理'}
                app.run();self.assertFalse(app.error or app.exception)

    def test_proposal_factor_report_model_portfolio_path_and_refresh(self):
        from streamlit.testing.v1 import AppTest
        from ui.components import WORKFLOW_PAGES
        connect,connect_ex=socket.socket.connect,socket.socket.connect_ex
        def local_only(original):
            def check(sock,address):
                self.assertIn(address[0],('127.0.0.1','::1','localhost'))
                return original(sock,address)
            return check
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);settings=load_settings();store=WorkflowStore(root,settings.data_root)
            workspace=Workspace(root,settings.data_root)
            with patch('ui.workflow_page.WorkflowStore',return_value=store),patch('ui.workspace.Workspace',return_value=workspace), \
                 patch('socket.socket.connect',local_only(connect)),patch('socket.socket.connect_ex',local_only(connect_ex)):
                app=AppTest.from_file(APP,default_timeout=150)
                app.session_state['research_context']={'page':WORKFLOW_PAGES[0]}
                app.run()
                def widget(kind,label):return next(w for w in getattr(app,kind) if w.label==label)
                widget('text_input','研究问题').set_value('真实冻结数据单月交互验收')
                widget('text_area','可检验假设').set_value('仅检验单因子诊断与模型证据分离')
                widget('text_area','预期机制').set_value('波动率描述风险差异')
                widget('multiselect','关联已有历史证据').set_value(['quarterly_v1'])
                widget('button','保存研究任务新版本').click().run()
                self.assertFalse(app.error or app.exception)
                self.assertEqual(store.tasks()[0]['classification'],'historical_backfill')
                widget('button','查看因子与诊断').click().run()
                app.selectbox(key='widget_workflow_source').set_value('quarterly_v1').run()
                app.date_input(key='widget_workflow_start').set_value(date(2025,1,1))
                app.date_input(key='widget_workflow_end').set_value(date(2025,1,31)).run()
                self.assertFalse(store.jobs())
                widget('button','启动单因子诊断').click().run()
                self.assertFalse(app.error or app.exception)
                self.assertEqual(store.jobs()[0]['state'],'complete',store.jobs()[0]['reason'])
                tables=[w.value.copy() for w in app.dataframe]
                app.run();self.assertEqual(len(store.jobs()),1)
                widget('button','启动单因子诊断').click().run();self.assertEqual(len(store.jobs()),1)
                app.radio(key='widget_mode').set_value('professional').run()
                for before,after in zip(tables,app.dataframe):pd.testing.assert_frame_equal(before,after.value)
                self.assertTrue(app.get('download_button'))
                widget('button','继续查看同源模型增量与组合').click().run()
                self.assertFalse(app.error or app.exception)
                self.assertEqual(app.header[0].value,WORKFLOW_PAGES[2])
                app.selectbox(key='widget_workflow_cell').set_value('M1_expanding_quarterly').run()
                app.selectbox(key='widget_workflow_phase').set_value(20).run()
                self.assertFalse(app.error or app.exception)
                app.selectbox(key='widget_workflow_source').set_value('price_volume_v1').run()
                self.assertTrue(any('证据与当前选择不同' in x.value for x in app.warning))
                widget('button','解除原证据关联，查看所选来源').click().run()
                self.assertFalse(app.error or app.exception)
                self.assertEqual(app.selectbox(key='widget_workflow_cell').value,'M0')
