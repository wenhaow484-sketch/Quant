"""Isolated V9 publication/UI QA; fixtures never publish real research data."""

from dataclasses import asdict
import importlib.util
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from quant_core.lake import sha256
from quant_core.published_experiments import research_sources
from quant_core.workbench_factors import active_factors
from quant_core.workbench import reports as sources
if find_spec('streamlit'):
    from ui import report_quality as quality
else:
    quality=None

requires_workbench=unittest.skipUnless(quality is not None,'Streamlit workbench environment required')


class V9WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = SimpleNamespace(warehouse=self.root,data_root=self.root,reports=self.root/'reports',
                                        state=self.root/'state')
        self.months = list(pd.period_range('2021-01', '2026-10', freq='M').astype(str))
        self.factors = sources.release_factors('v9')
        self.finance = dict(path='panel.json', sha256='a' * 64)
        self.market = research_sources()['price_volume_v1']['comparison']
        parts = {}
        for month in self.months:
            total = 0 if month == '2021-01' else 3
            ok = 0 if total == 0 else 2
            factors = {f.key: dict(ok=ok, why={} if not total else {'synthetic_missing': 1})
                       for f in self.factors}
            daily = self.write(month + '-daily.json', dict(
                dates=[month + '-04'], totals=[total],
                factors={key: [value] for key, value in factors.items()}))
            parts[month] = self.write(month + '.json', dict(
                statistics=dict(total=total, joint=ok, factors=factors), outputs=dict(daily=daily)))
        self.quality_ref = self.write('quality.json', dict(
            kind='workbench_factor_quality_v1',
            dependencies=dict(finance=self.finance, market=self.market),
            series={f.key: asdict(f) for f in self.factors}, months=parts))
        self.release = dict(published=True, panel=self.finance, quality=self.quality_ref)
        config = self.root / 'config'
        config.mkdir()
        (config / 'ml_complete_release_v9.json').write_text('{}', encoding='utf-8')
        self.addCleanup(patch.stopall)
        patch('quant_core.workbench.reports.PROJECT_ROOT', self.root).start()
        # Persisted page selections belong to this fixture, never the real user workspace.
        patch('quant_core.lab_store.PROJECT_ROOT', self.root).start()
        from quant_core.lab_store import LabStore
        LabStore(self.settings).save_view('library', {'domain': '财务与冻结因子目录'})
        self.local = patch('quant_core.workbench.reports.local_json', return_value=self.release).start()

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf-8')
        return dict(path=name, sha256=sha256(path))

    def index(self):
        return sources.QualityIndex(self.settings, version=sources.current_finance_version())

    def test_unpublished_local_panel_keeps_v8(self):
        self.release.clear()
        self.release['local_panel'] = self.finance
        self.assertEqual(sources.current_finance_version(), 'v8')
        self.release['published'] = False
        self.assertEqual(sources.current_finance_version(), 'v8')

    @requires_workbench
    def test_published_v9_uses_same_registry_for_timeline_and_records(self):
        self.assertEqual(sources.current_finance_version(), 'v9')
        index = self.index()
        self.assertFalse(index.issues)
        self.assertEqual(index.overview(), (207, 138))
        self.assertEqual(index.digest, self.quality_ref['sha256'])
        original = {f.key: f for f in active_factors()}
        self.assertEqual(len(index.items), 13)
        for factor in index.items:
            self.assertEqual(factor.version, 'V9' if factor.source == 'finance' else original[factor.key].version)
        rows = index.timeline()['rows']
        self.assertEqual(rows, index.rows())
        records = quality.factor_records(index)
        self.assertEqual(list(records), [factor.key for factor in index.items])
        for factor in index.items:
            self.assertEqual(records[factor.key]["formula"], factor.formula)
        self.assertEqual(sum(row["version"] == "V9" for row in records.values()), 8)
        self.assertEqual(index.days('2022-01', 'ep')[0]['ok'], 2)

    @requires_workbench
    def test_quality_page_consumes_v9_index_without_execution_entry(self):
        timeline = Mock()
        with patch.object(quality, 'st') as st, patch.object(quality, 'section') as section, \
                patch.object(quality, 'saved', return_value={}), \
                patch('ui.market_factors.visible_months', return_value=self.months[:12]), \
                patch.object(quality, 'component', return_value=timeline):
            quality.finance_quality(self.settings)
        self.assertIn('财务 V9', section.call_args.args[1])
        st.write.assert_called_with('八项均有效 138 个证券日 / 量价合格 207 个证券日。')
        data = timeline.call_args.kwargs['data']
        self.assertEqual(data['months'], self.months[:12])
        self.assertEqual(sum(data['totals']), 33)
        self.assertEqual(data['rows'][0]['valid'], 22)
        self.assertEqual(len(data['rows']), 13)

    def test_zero_sample_and_hash_failure_remain_distinct(self):
        index = self.index()
        self.assertEqual(index.cell('2021-01', 'ep'), dict(ok=0, why={}))
        self.assertEqual(index.timeline()['totals'][0], 0)
        self.assertEqual(index.days('2021-01', 'ep')[0]['total'], 0)
        (self.root / '2022-01.json').write_text('corrupt', encoding='utf-8')
        broken = self.index()
        self.assertIn('哈希', broken.issues['2022-01'])
        self.assertIsNone(broken.cell('2022-01', 'ep'))
        self.assertEqual(broken.overview(), (None, None))
        self.assertIsNone(broken.rows()[0]['valid'])
        self.assertIsNone(broken.timeline()['totals'][12])
        (self.root / '2022-02.json').unlink()
        missing = self.index()
        self.assertIn('缺少', missing.issues['2022-02'])
        self.assertNotEqual(missing.issues['2022-02'], missing.issues['2022-01'])

    def test_security_gaps_bind_pool_day_and_reconcile_bp_review(self):
        index = self.index()
        self.assertIsNone(index.residual_ref)
        day = '2022-01-04'
        base = dict(month_key='2022-01', ord=1, stock_code='000001.SZ', security_id='first',
                    trade_date=day, factor='bp', report_period='2021-09-30', price_volume_valid=True,
                    reason='ordinary_equity_scope_or_version')

        def parquet_ref(name, rows):
            path = self.root / (name + '.parquet')
            pd.DataFrame(rows).to_parquet(path)
            return dict(path=path.name, sha256=sha256(path))

        index.residual_ref = parquet_ref('gaps', [base, dict(base, ord=2, price_volume_valid=False),
                                                   dict(base, ord=3, trade_date='2022-01-05')])
        book = parquet_ref('book', [dict(base, remaining_reason='reviewed_bp')])
        index.book_ref = self.write('book.json', dict(outputs=dict(remaining=book)))
        sample = dict(day=day, total=2, ok=1, why={'reviewed_bp': 1})
        rows = index.missing_securities('bp', sample)
        self.assertEqual(rows[['security_id', 'reason']].values.tolist(), [['first', 'reviewed_bp']])
        with self.assertRaisesRegex(ValueError, '数量或原因'):
            index.missing_securities('bp', dict(sample, why={'different_reason': 1}))
        (self.root / 'gaps.parquet').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '哈希'):
            index.missing_securities('bp', sample)

    def test_dependency_mismatch_blocks_every_month(self):
        self.release['panel'] = dict(path='other.json', sha256='b' * 64)
        index = self.index()
        self.assertEqual(set(index.issues), set(self.months))
        self.assertEqual(index.overview(), (None, None))

    @requires_workbench
    def test_new_published_quality_reference_can_display_coverage_exits(self):
        self.assertEqual(self.index().overview(), (207, 138))
        root = json.loads((self.root / 'quality.json').read_text(encoding='utf-8'))
        month = json.loads((self.root / '2022-01.json').read_text(encoding='utf-8'))
        day = json.loads((self.root / '2022-01-daily.json').read_text(encoding='utf-8'))
        month['statistics']['joint'] = 1
        metric = dict(ok=1, why={'synthetic_corrected_value_excluded': 2})
        month['statistics']['factors']['ep'] = metric
        day['factors']['ep'] = [metric]
        month['outputs']['daily'] = self.write('corrected-daily.json', day)
        root['months']['2022-01'] = self.write('corrected-month.json', month)
        self.release['panel'] = dict(path='corrected-panel.json', sha256='b' * 64)
        root['dependencies']['finance'] = self.release['panel']
        self.release['quality'] = self.write('corrected-quality.json', root)
        latest = self.index()
        self.assertFalse(latest.issues)
        self.assertEqual(latest.overview(), (207, 137))
        self.assertEqual(latest.days('2022-01', 'ep')[0]['ok'], 1)
        ep = next(row for row in latest.timeline()['rows'] if row['key'] == 'ep')
        self.assertEqual(ep['valid'], 137)
        self.assertEqual(quality.factor_records(latest)["ep"]["sample"], "137 / 207 个证券日")

    def test_daily_hash_failure_does_not_replace_verified_monthly_values(self):
        index = self.index()
        (self.root / '2022-01-daily.json').write_text('corrupt', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '哈希'):
            index.days('2022-01', 'ep')
        self.assertEqual(index.cell('2022-01', 'ep')['ok'], 2)

    @requires_workbench
    def test_streamlit_app_routes_quality_and_library_to_synthetic_v9(self):
        from streamlit.testing.v1 import AppTest

        app_path = Path(__file__).resolve().parents[1] / 'ui' / 'app.py'
        with patch('quant_core.config.load_settings', return_value=self.settings):
            app = AppTest.from_file(str(app_path)).run(timeout=20)
            self.assertFalse(app.exception)
            self.assertEqual(app.radio[0].options, ['今日决策', '因子研究', '实验与回测', '数据与运维'])
            app.radio[0].set_value('数据与运维').run(timeout=20)
            app.button(key='cov_finance_overview').click().run(timeout=20)
            app.button(key='cov_detail_finance_all').click().run(timeout=20)
            html = ''.join(element.value for element in app.get('html'))
            self.assertIn('财务 V9', html)
            self.assertIn('八项均有效 138 个证券日', ' '.join(e.value for e in app.markdown))
            app.radio[0].set_value('因子研究').run(timeout=20)
            next(r for r in app.radio if r.label == '因子库视图').set_value('财务与冻结因子目录').run(timeout=20)
            self.assertFalse(app.exception)
            picker = next(s for s in app.selectbox if s.label == "查找财务或冻结因子")
            self.assertEqual(len(picker.options), 13)
            sheets = []
            for factor in self.index().items:
                next(s for s in app.selectbox if s.label == "查找财务或冻结因子").select(factor.key).run(timeout=20)
                self.assertFalse(app.exception)
                self.assertIn(factor.formula, [c.value for c in app.code])
                sheets.append("".join(e.value for e in app.get("html")))
            html = "".join(sheets)
            self.assertEqual(html.count("· V9"), 8)

    @requires_workbench
    def test_streamlit_daily_selection_displays_same_monthly_and_daily_reason(self):
        from streamlit.testing.v1 import AppTest

        app_path = Path(__file__).resolve().parents[1] / 'ui' / 'app.py'
        with patch('quant_core.config.load_settings', return_value=self.settings):
            from quant_core.lab_store import LabStore
            LabStore(self.settings).save_view('navigation', {'page': '数据与运维'})
            LabStore(self.settings).save_view('quality/v9', {'cell': dict(factor='ep', month='2022-01')})
            app = AppTest.from_file(str(app_path))
            app.query_params.update({'page': '数据与运维', 'view': 'finance'})
            app.run(timeout=20)
            self.assertFalse(app.exception)
            self.assertIn('synthetic_missing 1', ' '.join(e.value for e in app.markdown))
            html = ''.join(element.value for element in app.get('html'))
            self.assertIn('2022-01-04', html)
            self.assertIn('synthetic_missing 1', html)
            self.assertIn(self.quality_ref['sha256'][:12], app.caption[0].value)
            (self.root / '2022-01-daily.json').write_text('corrupt', encoding='utf-8')
            app.run(timeout=20)
            self.assertFalse(app.exception)
            self.assertIn('逐日统计待核', app.warning[0].value)
            self.assertIn('哈希', app.warning[0].value)
            self.assertIn('有效 **2 / 3**', ' '.join(e.value for e in app.markdown))
            html = ''.join(element.value for element in app.get('html'))
            self.assertNotIn('2022-01-04', html)

    @requires_workbench
    def test_streamlit_unpublished_local_panel_displays_verified_v8_records(self):
        from streamlit.testing.v1 import AppTest

        root = json.loads((self.root / 'quality.json').read_text(encoding='utf-8'))
        root['series'] = {f.key: asdict(f) for f in sources.release_factors('v8')}
        self.release['quality'] = self.write('v8-quality.json', root)
        self.release['published'] = False
        self.release['local_panel'] = self.finance
        app_path = Path(__file__).resolve().parents[1] / 'ui' / 'app.py'
        with patch('quant_core.config.load_settings', return_value=self.settings):
            app = AppTest.from_file(str(app_path)).run(timeout=20)
            app.radio[0].set_value('数据与运维').run(timeout=20)
            app.button(key='cov_finance_overview').click().run(timeout=20)
            app.button(key='cov_detail_finance_all').click().run(timeout=20)
            self.assertFalse(app.exception)
            html = ''.join(element.value for element in app.get('html'))
            self.assertIn('财务 V8', html)
            self.assertNotIn('财务 V9', html)
            app.radio[0].set_value('因子研究').run(timeout=20)
            next(r for r in app.radio if r.label == '因子库视图').set_value('财务与冻结因子目录').run(timeout=20)
            self.assertFalse(app.exception)
            picker = next(s for s in app.selectbox if s.label == "查找财务或冻结因子")
            self.assertEqual(len(picker.options), 13)
            sheets = []
            for factor in self.index().items:
                next(s for s in app.selectbox if s.label == "查找财务或冻结因子").select(factor.key).run(timeout=20)
                self.assertFalse(app.exception)
                self.assertIn(factor.formula, [c.value for c in app.code])
                sheets.append("".join(e.value for e in app.get("html")))
            html = "".join(sheets)
            self.assertEqual(html.count("· V8"), 8)
            self.assertNotIn('· V9', html)

    def browser_module(self):
        if importlib.util.find_spec('playwright') is None:
            self.skipTest('Optional browser acceptance requires Playwright')
        path = Path(__file__).with_name('browser_workbench.py')
        spec = importlib.util.spec_from_file_location('v9_browser_acceptance', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_browser_v9_requirement_rejects_fallback_before_reading_archive(self):
        browser = self.browser_module()
        with patch.object(browser, 'current_finance_version', return_value='v8'), \
                patch.object(browser, 'QualityIndex') as index:
            with self.assertRaisesRegex(ValueError, 'active publication is v8'):
                browser.finance_index(self.settings, 'v9')
            index.assert_not_called()

    def test_browser_default_keeps_current_version_without_requiring_v9_files(self):
        browser = self.browser_module()
        index = SimpleNamespace(issues={})
        with patch.object(browser, 'current_finance_version', return_value='v8'), \
                patch.object(browser, 'QualityIndex', return_value=index):
            self.assertEqual(browser.finance_index(self.settings), ('v8', index))

    def test_browser_required_v9_reconciles_accepted_public_coverage(self):
        browser = self.browser_module()
        release = dict(published=True, panel=self.finance, quality=self.quality_ref,
                       baseline=dict(path='baseline.json', sha256='c'*64))
        summary = dict(stage='complete', version='ml_complete_v9', panel=self.finance['sha256'],
                       baseline='c'*64, coverage=[dict(pool='price_volume', factor=f.key, denominator=207, after=138)
                            for f in self.factors if f.source=='finance'] +
                       [dict(pool='price_volume', factor='all_eight', denominator=207, after=138)])
        (self.root/'config/ml_complete_release_v9.json').write_text(json.dumps(release), encoding='utf-8')
        (self.root/'docs').mkdir()
        target = self.root/'docs/ml_complete_v9_summary.json'
        target.write_text(json.dumps(summary), encoding='utf-8')
        index = Mock(issues={}, digest=self.quality_ref['sha256'], items=self.factors)
        index.overview.return_value = (207, 138)
        index.rows.return_value = [dict(key=f.key, total=207, valid=138) for f in self.factors]
        index.reader.json.return_value = dict(dependencies=dict(stage='complete'))
        with patch.object(browser, 'ROOT', self.root), \
                patch.object(browser, 'current_finance_version', return_value='v9'), \
                patch.object(browser, 'QualityIndex', return_value=index):
            self.assertEqual(browser.finance_index(self.settings, 'v9'), ('v9', index))
            summary['coverage'][-1]['after'] = 139
            target.write_text(json.dumps(summary), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'common coverage differs'):
                browser.finance_index(self.settings, 'v9')


if __name__ == '__main__':
    unittest.main()
