"""合成报表与披露证据，不使用真实证券的金额或供应商账号。"""

from types import SimpleNamespace
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.financial_collection import (
    audit_versions,
    bind_collection,
    bulk_tasks,
    multiset,
    normalized,
    report_task,
    windows,
)
from quant_core.financial_disclosure import read_statements
from quant_core.financial_factors import FACTORS, FinancialState, Missing, available_time, event_stream
from quant_core.financial_fields import KEYS, NATIVE
from quant_core.financial_mart import join_signals
from quant_core.financial_revisions import version_changes
from quant_core.financial_warehouse import standardize, verified_groups
from quant_core.lake import json_new, parquet_new
from quant_core.market_month import file_reference
from quant_core.reference_data import validate_request


SYMBOL = '000001.SZ'


def statement(period='2023q4', day='2024-03-15', version='a', **values):
    data = dict.fromkeys(NATIVE, np.nan)
    data.update(
        net_profit=12,
        operating_cashflow=18,
        parent_profit=10,
        revenue=90,
        operating_cost=54,
        total_assets=120,
        total_liabilities=48,
        total_equity=72,
        parent_equity=60,
    )
    data.update(values)
    return SimpleNamespace(
        stock_code=SYMBOL,
        security_id='stable',
        report_period=period,
        announced_on=pd.Timestamp(day),
        if_adjusted=0,
        version_id=version,
        balance_check='pass',
        **data,
    )


def proof(row, field, *, form='industrial_statement', scope='consolidated', basis='PRC_CAS'):
    return dict(
        version_id=row.version_id,
        field=field,
        report_period=row.report_period,
        format=form,
        disclosure_date=str(row.announced_on.date()),
        document_sha256='doc-' + row.version_id,
        pdf_page=3,
        currency='CNY',
        scope=scope,
        accounting_standard=basis,
        period_basis=(
            'instant'
            if field in ('total_assets', 'parent_equity', 'total_liabilities', 'total_equity')
            else 'ytd'
        ),
        admission_class='B',
        security_id='stable',
        reason='matched',
    )


def feed(state, row, **metadata):
    state.apply(row.report_period, [row], {(row.version_id, k): proof(row, k, **metadata) for k in NATIVE})


class FinancialTests(unittest.TestCase):
    def test_increment_distinguishes_restatement_backfill_and_source_withdrawal(self):
        def event(version, date, q='2023q4'):
            return dict(
                stock_code=SYMBOL, report_period=q, announced_on=pd.Timestamp(date), version_id=version
            )

        original = event('a', '2024-03-01')
        unchanged = event('same', '2024-03-06')
        duplicate = event('reprinted', '2024-03-07')
        later = [
            event('replacement', '2024-03-01'),
            event('backfill', '2024-03-04'),
            event('revised', '2024-05-08'),
            event('new', '2024-05-10', '2024q1'),
            unchanged,
            duplicate,
            duplicate,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            old, new = (Path(tmp) / name for name in ('old.parquet', 'new.parquet'))
            parquet_new(pd.DataFrame([original, unchanged, duplicate]), old)
            parquet_new(pd.DataFrame(later), new)
            changes = version_changes([str(old)], [str(new)], '2024-04-01')
        self.assertEqual(
            set(changes),
            {
                'previous_version_not_returned',
                'new_version_at_existing_disclosure',
                'late_historical_disclosure',
                'new_disclosure_for_existing_period',
                'new_report_period',
                'unchanged',
                'multiplicity_changed',
            },
        )
        self.assertTrue(all(item['versions'] == 1 for item in changes.values()))
        self.assertEqual(changes['multiplicity_changed']['current_rows'], 2)

    def test_version_probes_fit_the_existing_request_contract(self):
        class Validated(Exception):
            pass

        def check_before_transport(settings, tasks, **options):
            for task in tasks:
                validate_request(task['method'], task['params'])
            self.assertIn('actual_disclosure_date', tasks[-1]['params']['fields'])
            raise Validated

        with patch('quant_core.reference_data.collect', side_effect=check_before_transport):
            with self.assertRaises(Validated):
                audit_versions(None)

    def test_scope_batches_and_increment_rescan_old_periods(self):
        symbols = [f'{i:06}.SZ' for i in range(1, 8)]
        tasks = bulk_tasks(symbols, '2018q1', '2026-11-06', 3)
        detail = [t['params'] for t in tasks if '_keys' not in t['id']]
        self.assertEqual(list(windows('2018q1', '2026-11-06'))[-1], ('2026q1', '2026q3'))
        self.assertTrue(all(not p['is_latest'] for p in detail))
        for pair in windows('2018q1', '2026-11-06'):
            self.assertEqual(
                [s for p in detail if (p['start_quarter'], p['end_quarter']) == pair for s in p['symbol']],
                symbols,
            )
        self.assertEqual(list(windows('2018q1', '2027-03-01'))[0], ('2018q1', '2019q4'))

    def test_raw_semantics_and_split_multiplicity(self):
        task = report_task('x', [SYMBOL], '2024q1', '2024q1', '2024-05-01', fields=KEYS)
        frame = pd.DataFrame([[SYMBOL, '2024q1', '20240430', 0]], columns=KEYS)
        normalized(frame, task)
        for column, value in [
            ('quarter', '2024q2'),
            ('date', '20240502'),
            ('date', '20240301'),
            ('if_adjusted', 2),
            ('symbol', '999999.BJ'),
        ]:
            with self.subTest(column=column), self.assertRaises(ValueError):
                normalized(frame.assign(**{column: value}), task)
        self.assertNotEqual(multiset(pd.concat([frame, frame]), KEYS), multiset(frame, KEYS))
        tasks = bulk_tasks([SYMBOL, '000002.SZ'], '2024q1', '2024-05-01', 2)
        items = [(dict(task=t), f) for t, f in zip(tasks, [pd.concat([frame, frame]), frame, frame.iloc[:0]])]
        with patch('quant_core.financial_warehouse.collection_frames', return_value=items), self.assertRaises(
            ValueError
        ):
            list(verified_groups(None, None, tasks))

    def test_raw_ordinals_identity_and_balance_not_parent_equity(self):
        r = statement()
        raw = dict(zip(KEYS, [SYMBOL, r.report_period, '20240315', 0])) | {
            v: getattr(r, k) for k, v in NATIVE.items()
        }
        item = dict(record={'batch_id': 'batch'}, fetched_at='2026-10-01T08:00:00+00:00')
        out = standardize(pd.DataFrame([raw, raw, raw | {'bs_total_liab': 49}]), item, {SYMBOL: 'stable'})
        self.assertEqual(out.balance_check.tolist(), ['pass', 'pass', 'fail'])
        self.assertEqual(out.raw_ordinal.tolist(), [0, 1, 2])
        self.assertEqual(out.version_id.nunique(), 2)
        self.assertTrue(out.admission_class.eq('C').all())
        with self.assertRaises(ValueError):
            standardize(pd.DataFrame([raw]), item, {})

    def test_date_precision_late_received_and_future_decisions(self):
        date_only = available_time('2024-03-15')
        self.assertGreater(date_only, pd.Timestamp('2024-03-15 15:01+08:00'))
        after_close = pd.Timestamp('2024-03-15 18:00+08:00')
        self.assertEqual(available_time(after_close, 'timestamp'), after_close)
        actual = pd.Timestamp('2026-10-01 17:00+08:00')
        self.assertEqual(available_time('2024-03-15', evidence_class='A', received_at=actual), actual)
        with self.assertRaises(ValueError):
            available_time('2024-03-15', evidence_class='A')
        with self.assertRaises(ValueError):
            available_time('2024-03-15', evidence_class='C')

    def test_ttm_single_and_mean_independent_recompute(self):
        state = FinancialState()
        # 独立四个单季 10、20、30、40，次年一二季度 11、22。滚动年为 30+40+11+22。
        for q, flow, assets in [
            ('2022q1', 10, 70),
            ('2022q2', 30, 80),
            ('2022q4', 100, 100),
            ('2023q1', 11, 110),
            ('2023q2', 33, 120),
        ]:
            feed(state, statement(q, version=q, net_profit=flow, total_assets=assets))
        q = pd.Period('2023q2', freq='Q')
        self.assertEqual(state.single_quarter('net_profit', q), 22)
        self.assertEqual(state.ttm('net_profit', q, {}), 103)
        self.assertEqual(state.mean_balance('total_assets', q, {}), 100)
        self.assertAlmostEqual(state.snapshot()['net_profit_to_assets_ttm'], 1.03)
        with self.assertRaises(ValueError):
            state.single_quarter('total_assets', q)
        with self.assertRaises(Missing):
            state.single_quarter('net_profit', pd.Period('2022q4', freq='Q'))

    def test_conflict_is_field_scoped_and_old_restatement_keeps_new_period(self):
        state = FinancialState()
        old = statement('2022q4', version='original', total_assets=80)
        feed(state, old)
        feed(state, statement())
        a = statement('2022q4', '2024-05-01', 'restated', total_assets=95)
        b = statement('2022q4', '2024-05-01', 'conflict', total_assets=100)
        state.apply(a.report_period, [a, b], {})
        result = state.snapshot()
        self.assertEqual(result['report_period'], '2023q4')
        self.assertIn('same_day_field_conflict', result['net_profit_to_assets_ttm_status'])
        self.assertEqual(result['liabilities_to_assets_status'], 'valid')
        self.assertEqual(result['parent_roe_ttm_status'], 'valid')

    def test_nonpositive_loss_scope_format_and_no_imputation(self):
        state = FinancialState()
        feed(state, statement('2022q4', version='old', net_profit=-1, parent_equity=-2, revenue=0))
        feed(state, statement(net_profit=2), form='bank')
        result = state.snapshot()
        self.assertEqual(result['profit_transition'], 'turnaround')
        self.assertEqual(result['gross_margin_ttm_status'], 'not_applicable_financial_statement')
        self.assertEqual(result['parent_roe_ttm_status'], 'negative_parent_equity')
        self.assertEqual(result['revenue_growth_ttm_status'], 'zero_prior_revenue')
        feed(state, statement('2022q4', version='prior', net_profit=1))
        feed(state, statement(net_profit=-9), scope='parent')
        self.assertEqual(state.snapshot()['net_profit_to_assets_ttm_status'], 'incomparable_accounting_scope')
        feed(state, statement(net_profit=-9))
        self.assertEqual(state.snapshot()['profit_transition'], 'turned_to_loss')
        self.assertLess(state.snapshot()['net_profit_to_assets_ttm'], 0)

    def test_future_append_preserves_past_and_unverified_change_blocks(self):
        rows = [statement('2022q4', '2023-03-01', 'old'), statement()]
        change = statement('2022q4', '2024-05-01', 'changed', total_assets=10)
        evidence = pd.DataFrame([proof(r, k) for r in rows for k in NATIVE])

        def events(records):
            return event_stream(pd.DataFrame([vars(r) for r in records]), evidence)

        anchor = pd.DataFrame(
            dict(
                security_id=['stable'] * 3 + ['new'],
                feature_available_at=pd.to_datetime(
                    ['2024-03-15 15:01', '2024-03-16 15:01', '2024-05-02 15:01', '2024-03-15 15:01']
                ).tz_localize('Asia/Shanghai'),
            )
        )
        original = join_signals(anchor, events(rows))
        revised = join_signals(anchor, events([*rows, change]))
        pd.testing.assert_frame_equal(original.iloc[:2], revised.iloc[:2])
        self.assertEqual(revised.iloc[1].net_profit_to_assets_ttm_status, 'valid')
        self.assertEqual(revised.iloc[2].net_profit_to_assets_ttm_status, 'unverified_version_total_assets')
        self.assertEqual(revised.iloc[3].liabilities_to_assets_status, 'no_admitted_disclosure')
        empty_archive = events(rows).iloc[:0].copy()
        empty_archive['security_id'] = empty_archive.security_id.astype(object)
        isolated = join_signals(anchor.iloc[[0]], empty_archive).iloc[0]
        self.assertTrue(pd.isna(isolated.net_profit_to_assets_ttm))
        self.assertEqual(isolated.net_profit_to_assets_ttm_status, 'no_admitted_disclosure')
        stale = anchor.iloc[[1]].assign(feature_available_at=pd.Timestamp('2025-01-01T15:01:00+08:00'))
        self.assertEqual(
            join_signals(stale, events(rows)).iloc[0].net_profit_to_assets_ttm_status, 'stale_report'
        )

    def test_public_disclosure_without_supplier_version_stops_old_value(self):
        row = statement()
        archive = pd.DataFrame([vars(row)])
        known = [proof(row, k) for k in NATIVE]
        missing = proof(row, 'total_assets') | dict(
            report_period='2024q1',
            disclosure_date='2024-04-28',
            version_id=None,
            admission_class='C',
            reason='no_supplier_disclosure_version',
        )
        events = event_stream(archive, pd.DataFrame(known + [missing]))
        self.assertEqual(events.iloc[0].liabilities_to_assets_status, 'valid')
        self.assertEqual(events.iloc[-1].report_period, '2024q1')
        self.assertTrue(pd.isna(events.iloc[-1].liabilities_to_assets))
        self.assertEqual(events.iloc[-1].usable_from, pd.Timestamp('2024-04-29 00:00+08:00'))

    def test_first_future_evidence_cannot_backfill_status_or_age(self):
        prior = statement('2022q4', '2023-03-01', 'unreviewed')
        later = statement('2023q4', '2024-03-15', 'first-proof')
        archive = pd.DataFrame([vars(prior), vars(later)])
        evidence = pd.DataFrame([proof(later, k) for k in NATIVE])
        self.assertTrue(event_stream(archive.iloc[:1], evidence.iloc[:0]).empty)
        events = event_stream(archive, evidence)
        self.assertEqual(len(events), 1)
        earlier_signal = pd.DataFrame([dict(security_id='stable', feature_available_at=pd.Timestamp('2024-03-15 15:01+08:00'))])
        result = join_signals(earlier_signal, events).iloc[0]
        self.assertEqual(result.liabilities_to_assets_status, 'no_admitted_disclosure')
        self.assertTrue(pd.isna(result.report_period) and pd.isna(result.report_age_days))

    def test_identical_raw_inputs_reuse_canonical_receipt_and_reject_damage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            s = SimpleNamespace(warehouse=root, reports=root / 'reports')
            base = dict(
                kind='financial_collection_v1',
                inputs={'example': 'synthetic'},
                first='2018q1',
                cutoff='2024-06-30',
                batch_size=3,
                scope_codes=2,
            )
            output = []
            for i in range(2):
                child = root / f'run{i}.json'
                json_new(
                    child,
                    dict(
                        run=i,
                        results=[
                            dict(
                                status='OK',
                                task={'id': 't'},
                                record={'request_key': 'key', 'manifest_sha256': 'raw'},
                            )
                        ],
                    ),
                )
                ref = file_reference(s, child)
                receipt = root / f'receipt{i}.json'
                json_new(receipt, base | dict(pilot=ref, capacity=ref, collection=ref))
                output.append(bind_collection(s, receipt))
            self.assertEqual(*output)
            self.assertEqual(
                json.loads(output[0].read_text(encoding='utf8'))['collection']['path'], 'run0.json'
            )
            (root / 'run0.json').write_text('{}', encoding='utf8')
            with self.assertRaises(ValueError):
                bind_collection(s, root / 'receipt1.json')

    def test_original_pdf_uses_consolidated_scope_and_currency(self):
        class Page:
            def get_text(self, sort=True):
                return (
                    '合并资产负债表\n2024年12月31日  2023年12月31日\n单位：元 币种：人民币\n'
                    '资产总计        100.00   80.00\n资产负债表\n资产总计        99.00   79.00'
                )

        item = dict(symbol=SYMBOL, quarter='2024q4', announced_on='2025-03-15', url='sample', sha256='abc')
        cells = read_statements([Page()], item)
        self.assertEqual([c['amount_cny'] for c in cells], [100, 80])
        self.assertEqual([c['report_period'] for c in cells], ['2024q4', '2023q4'])
