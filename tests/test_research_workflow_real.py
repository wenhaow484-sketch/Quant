"""Opt-in real frozen sources plus bounded Streamlit interactions; no training/network."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase,skipUnless
from unittest.mock import patch

from quant_core.config import load_settings
from quant_core.lab_store import LabStore
from quant_core.published_experiments import PublishedStudy,research_sources
from quant_core.research_workflow import WorkflowStore

APP=str(Path(__file__).resolve().parents[1]/'ui/app.py')


@skipUnless(os.getenv('QUANT_WORKFLOW_REAL_TEST')=='1','opt-in real frozen workflow acceptance')
class RealWorkflowTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        original=LabStore.__init__
        def isolated(store,settings):
            original(store,settings)
            store.workspace=Path(tmp.name)
            store.db=store.workspace/'workspace.sqlite3'
        override=patch.object(LabStore,'__init__',isolated)
        override.start()
        self.addCleanup(override.stop)

    def test_published_generators_still_bind_the_registered_implementations(self):
        """Infrastructure changes must not make an accepted engine unrecognizable."""
        import json
        import pandas as pd
        from quant_core import data_api, market_formula_store as formulas
        from quant_core.config import PROJECT_ROOT
        from quant_core.infra.publication import PublicationReader
        from quant_core.ml_finance_plan import PINS
        from quant_core.ml_finance_verify import verify

        settings = load_settings()
        reader = PublicationReader(settings)
        with (
            patch("socket.socket.connect", side_effect=AssertionError("no network")),
            patch("socket.socket.connect_ex", side_effect=AssertionError("no network")),
        ):
            result = verify(settings, json.loads(PINS.read_bytes()))
            self.assertEqual(result["failed"], 0)
            self.assertTrue(result["frozen_hashes"])
            pins = json.loads((PROJECT_ROOT / "config/market_formula_inputs_v1.json").read_bytes())
            for entry in pins["factors"].values():
                with self.subTest(name=entry["name"]):
                    job = reader.json(entry["job"])
                    self.assertEqual(job["state"], "complete")
                    self.assertEqual(entry["definition_sha256"], job["definition"]["sha256"])
                    self.assertEqual(
                        formulas._definition(entry["name"], entry["expression"]),
                        reader.json(job["definition"]),
                    )
                    period = max(job["months"])
                    record = reader.json(job["months"][period])
                    self.assertEqual(record["definition"], job["definition"])
                    expected = data_api.read_pinned_parquet(reader.file(record["data"]))
                    actual = formulas.preview_formula(settings, pins["market"], entry["expression"], period)
                    for field in actual.select_dtypes(include=["category"]):
                        actual[field] = actual[field].astype("str")
                    pd.testing.assert_frame_equal(actual, expected, check_exact=True, check_dtype=False)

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

    def test_pages_do_not_initialize_jobs_or_legacy_catalog(self):
        from streamlit.testing.v1 import AppTest
        from ui.report_layout import PAGES
        forbidden=AssertionError('read-only view attempted a write, query of retired catalog or diagnostic launch')
        with patch('legacy_ui.workspace.Workspace',side_effect=forbidden), \
             patch('legacy_ui.data.Catalog',side_effect=forbidden), \
             patch.object(WorkflowStore,'connection',side_effect=forbidden), \
             patch.object(LabStore,'register',side_effect=forbidden), \
             patch.object(LabStore,'launch',side_effect=forbidden), \
             patch('quant_core.workbench_quality.build',side_effect=forbidden), \
             patch('quant_core.workbench_recovery_quality.build',side_effect=forbidden):
            app=AppTest.from_file(APP,default_timeout=60).run()
            self.assertEqual(app.radio(key='workbench_page').value,PAGES[0])
            self.assertEqual(tuple(app.radio(key='workbench_page').options),PAGES)
            for name in PAGES:
                app.radio(key='workbench_page').set_value(name).run()
                self.assertFalse(app.error or app.exception)
                self.assertEqual(LabStore(load_settings()).list(),[])

    def test_frozen_model_and_phase_selection(self):
        from streamlit.testing.v1 import AppTest
        from quant_core.workbench.reports import Archive
        LabStore(load_settings()).save_view('diagnostics',{'open':True})
        LabStore(load_settings()).save_view('directory/example',{'topics':True})
        app=AppTest.from_file(APP,default_timeout=60)
        app.query_params['page']='研究实验'
        app.run()
        next(x for x in app.radio if x.label=='实验目录').set_value('example').run()
        def field(label):
            return next(x for x in app.selectbox if x.label==label)
        field('研究因子').set_value('bp').run()
        from quant_core.workbench.reports import current_finance_version
        from quant_core.workbench_factors import finance_label
        self.assertTrue(any(finance_label(current_finance_version())+' 尚无' in x.value for x in app.info))
        field('实验档案').set_value('quarterly_v1').run()
        self.assertFalse(app.error or app.exception)
        sources=Archive(load_settings(),'quarterly_v1')
        self.assertEqual(set(sources.model_results('diagnostic').model),set(sources.cells))
        app=AppTest.from_file(APP,default_timeout=60)
        app.query_params.update({'page':'研究实验','view':'account','result':'frozen/price_volume_v1/M0'})
        app.run()
        field('调仓起点').set_value(20).run()
        field('价格指数基准').set_value('关闭').run()
        self.assertEqual(field('调仓起点').value,20)
        self.assertFalse(app.error or app.exception)

    def test_one_registration_reaches_both_pages_and_hash_failure_is_visible(self):
        from dataclasses import replace
        import json
        from streamlit.testing.v1 import AppTest
        from quant_core.workbench_factors import active_factors
        from quant_core.workbench.reports import local_json

        factors=active_factors()
        extra=replace(factors[0],key='synthetic_factor',name='合成核验因子')
        with patch('quant_core.workbench.reports.active_factors',return_value=(*factors,extra)), \
             patch('quant_core.workbench.reports._QUALITY_INDEX_CACHE', {}):
            app=AppTest.from_file(APP,default_timeout=60).run()
            app.radio(key='workbench_page').set_value('数据与运维').run()
            app.button(key='cov_finance_overview').click().run()
            app.button(key='cov_detail_finance_all').click().run()
            next(s for s in app.selectbox if s.label == '时间轴年份').set_value('全部年份').run()
            rows=json.loads(app.get('bidi_component')[0].proto.json)['rows']
            self.assertEqual(len(rows),14)
            self.assertEqual(rows[-1]['cells'],[None]*70)
            app.radio(key='workbench_page').set_value('因子研究').run()
            next(r for r in app.radio if r.label == '因子库视图').set_value('财务与冻结因子目录').run()
            picker = next(s for s in app.selectbox if s.label == "查找财务或冻结因子")
            self.assertEqual(len(picker.options), 14)
            synthetic = next(i for i, name in enumerate(picker.options) if "合成核验因子" in name)
            picker.select_index(synthetic).run()
            self.assertFalse(app.exception)
            self.assertIn("来源待核", "".join(item.proto.body for item in app.get("html")))

        from quant_core.workbench.reports import current_finance_version
        release_file={'v9':'ml_complete_release_v9.json','v8':'ml_disclosure_release_v8.json',
                      'target_recovery_v1':'target_recovery_release_v1.json'}[current_finance_version()]
        def damaged_pin(name):
            value=local_json(name)
            return dict(value,quality=dict(value['quality'],sha256='0'*64)) if name.endswith(release_file) else value
        # The simulated change is in memory; the real release file deliberately keeps its mtime.
        with patch('quant_core.workbench.reports.local_json',side_effect=damaged_pin), \
             patch('quant_core.workbench.reports._QUALITY_INDEX_CACHE', {}):
            app=AppTest.from_file(APP,default_timeout=60)
            app.query_params.update({'page':'数据质量','view':'finance'})
            app.run()
            self.assertTrue(any('来源待核' in x.value for x in app.warning))
            data=json.loads(app.get('bidi_component')[0].proto.json)
            self.assertIn('哈希',data['issues']['2021-01'])
            self.assertIsNone(data['rows'][0]['valid'])
