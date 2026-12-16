"""Synthetic ledger integrity, source states and registry propagation."""

from dataclasses import asdict, replace
from datetime import date
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.lake import sha256
from quant_core.published_experiments import PublicationReader, research_sources
from quant_core.workbench_factors import active_factors
from quant_core.workbench_quality import summarize_rows
from quant_core.workbench.reports import QualityIndex, account, source_issue


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = SimpleNamespace(warehouse=self.root, data_root=self.root)

    def output(self, name, data):
        p = self.root / name
        p.write_text(json.dumps(data), encoding='utf-8')
        return dict(path=name, sha256=sha256(p))

    def test_registry_adds_unpublished_factor_and_keeps_existing_verified_counts(self):
        factor = active_factors()[0]
        extra = replace(factor, key='synthetic_factor', name='合成因子')
        daily, summary = summarize_rows(
            [
                (date(2021, 2, 8), '@pool', '@ok', 3),
                (date(2021, 2, 8), factor.key, '@ok', 2),
                (date(2021, 2, 8), factor.key, 'unrecorded', 1),
            ],
            (factor,),
        )
        day = self.output('day.json', daily)
        month = self.output(
            'month.json', dict(statistics=dict(total=3, joint=2, factors=summary), outputs=dict(daily=day))
        )
        all_months = pd.period_range('2021-01', '2026-10', freq='M').astype(str)
        finance = dict(path='v7.json', sha256='a' * 64)
        deps = dict(finance=finance, market=research_sources()['price_volume_v1']['comparison'])
        root = self.output(
            'root.json',
            dict(
                kind='workbench_factor_quality_v1',
                dependencies=deps,
                series={factor.key: asdict(factor)},
                months={m: month for m in all_months},
            ),
        )

        def local_config(path):
            return root if path.endswith('workbench_quality_v1.json') else {'panel': finance}

        with patch('quant_core.workbench.reports.local_json', side_effect=local_config):
            q = QualityIndex(self.settings, (factor, extra))
            self.assertEqual([r['key'] for r in q.timeline()['rows']], [factor.key, extra.key])
            self.assertIsNone(q.rows()[1]['valid'])
            self.assertEqual(q.rows()[0]['valid'], 140)
            self.assertEqual(q.days('2021-02', factor.key)[0]['why'], {'unrecorded': 1})
            if importlib.util.find_spec('streamlit'):
                from ui.report_quality import factor_records

                records = factor_records(q)
                self.assertEqual(list(records), [factor.key, extra.key])
                self.assertEqual(records[extra.key]["name"], "合成因子")
                self.assertEqual(records[extra.key]["coverage"], "来源待核")
            (self.root / 'day.json').write_text('corrupt', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '哈希'):
                q.days('2021-02', factor.key)
            self.assertEqual(q.cell('2021-02', factor.key)['ok'], 2)
            (self.root / 'month.json').unlink()
            broken = QualityIndex(self.settings, (factor,))
            self.assertEqual(broken.overview(), (None, None))
            self.assertIn('缺少', broken.issues['2021-02'])
            self.assertIsNone(broken.cell('2021-02', factor.key))

    @unittest.skipUnless(importlib.util.find_spec("streamlit"), "需要工作台环境")
    def test_same_horizon_accounts_require_matching_publications_and_phase_counts(self):
        from ui.mining_library import _comparison_context

        pin = {"path": "test.json", "sha256": "a" * 64}
        case = dict(algorithm="SingleFactor", horizon=20, phases=[0,1],
                    contract=dict(max_positions=4, fill_policy="daily_open_quote_all_or_none"),
                    benchmark={"code": "000852.SH"}, window=["2025-01-02", "2026-10-30"])
        entry = dict(id="old", publication=pin, cases=[case])
        compared = dict(jobs={"20": {"SingleFactor": dict(run="old", release=pin)}},
                        accounts=[dict(run="old", algorithm="SingleFactor", horizon=20, positions=4, phases=2)])
        context = _comparison_context([entry], compared)
        self.assertIn("容量未核验", context["capacity"])
        self.assertEqual(context["benchmark"], "000852.SH")
        self.assertEqual(context["sample"], "2025-01-02 至 2026-10-30")
        for change in (dict(id="new"), dict(publication=pin | dict(sha256="b" * 64)),
                       dict(cases=[case | dict(phases=[0])])):
            with self.assertRaises(ValueError):
                _comparison_context([entry | change], compared)

    def test_source_hash_failure_is_distinct_from_absent(self):
        self.assertNotEqual(source_issue(ValueError('冻结哈希冲突')), source_issue(FileNotFoundError()))

    def test_missing_holdings_not_reported_as_cash_and_phase_isolation(self):
        reader = PublicationReader(self.settings)
        refs = {}
        fixtures = {
            'nav': "SELECT DATE '2025-01-02' AS date, 20.0 cash, 100.0 equity, 0.0 locked_value, 1 positions, 80.0 gross_traded, 0.0 costs",
            'holdings': "SELECT DATE '2025-01-02' AS date,'test' stock_code,'test' security_id, DATE '2025-01-02' entry_date, DATE '2025-01-02' mark_date, 80.0 AS value, false stale, false overdue",
            'orders': "SELECT DATE '2025-01-02' AS date,'test' stock_code,'test' security_id, 'buy' side, 'simulated' status, 1.0 units, 80.0 gross, 0.0 fee, 0.0 slippage",
        }
        with duckdb.connect() as con:
            for name, query in fixtures.items():
                path = self.root / (name + '.parquet')
                con.execute(
                    "COPY (SELECT f.*, 'M0' strategy,p.phase,'base' scenario FROM ("
                    + query
                    + ") f CROSS JOIN (VALUES (0),(1)) p(phase)) TO ? (FORMAT PARQUET)",
                    [str(path)],
                )
                refs[name] = {'path': path.name, 'sha256': sha256(path)}
        archive = SimpleNamespace(
            plan=SimpleNamespace(phases=(0, 1), backtest=SimpleNamespace(initial_cash=100)),
            output=lambda name, _: reader.file(refs[name]),
            phases=lambda _: pd.DataFrame([{'phase': 0, 'total_return': 0}]),
        )
        rows, _, _, issues = account(archive, 'M0', 0)
        self.assertFalse(issues)
        self.assertEqual(rows[0]['holdings'][0]['weight'], 0.8)
        self.assertEqual(len(rows[0]['orders']), 1)
        (self.root / 'holdings.parquet').unlink()
        rows, _, _, issues = account(archive, 'M0', 0)
        self.assertIn('缺少', issues['holdings'])
        self.assertIsNone(rows[0]['holdings'])
        self.assertEqual(rows[0]['cash'], 20)
