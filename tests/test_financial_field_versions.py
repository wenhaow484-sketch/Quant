"""合成数字只检验状态机，真实公告的金额和披露边界由独立发布验收读取。"""

import json
import unittest

import pandas as pd

from quant_core.financial_field_facts import compile_journal, field_event_stream, prepare_checks, resolve_fact
from quant_core.financial_factors import available_time
from test_financial_warehouse import statement, proof


def cell(raw, amount, *, field='net_profit', origin='supplier_with_filing', column='current', **extra):
    evidence = proof(raw, field)
    evidence.update(
        stock_code=raw.stock_code,
        source_type=origin,
        source_url='fixture/' + raw.version_id,
        supplier_version_id=raw.version_id if origin == 'supplier_with_filing' else None,
        original_amount=str(amount),
        original_unit='元',
        amount_cny=amount,
        filing_period=raw.report_period,
        column=column,
        document_kind='report',
        pdf_received_at='2027-01-03T09:00:00Z',
        evidence_read_at='2027-01-04T06:00:00Z',
        issuer_check='labelled_stock_code',
        signed_audit_cell=False,
        independent_conflict=False,
        evidence_issue=None,
        notice_resolution=None,
    )
    return evidence | extra


def raw_table(*rows):
    return pd.DataFrame([vars(row) for row in rows])


class FinancialFieldVersionTests(unittest.TestCase):
    def setUp(self):
        self.first = statement(day='2024-03-01', version='a', net_profit=-12)
        self.next = statement(day='2024-04-25', period='2024q1', version='b')
        self.comparison = statement(day='2025-03-17', version='filing-c')

    def history(self, extra, *, additional_raw=()):
        checks = [cell(self.first, -12), cell(self.next, 12), *extra]
        return compile_journal(raw_table(self.first, self.next, *additional_raw), pd.DataFrame(checks), set())

    def test_official_same_value_without_supplier_keeps_first_availability_and_latest_quarter(self):
        later = cell(self.comparison, -12, origin='official_filing', column='comparative')
        j = self.history([later])
        events = j.loc[j.field.eq('net_profit') & j.report_period.eq('2023q4')]
        p, confirmed = [json.loads(s) for s in events.source]
        self.assertEqual(list(events.action), ['new_evidence', 'same_value_confirmation'])
        self.assertEqual((p['fact_id'], p['usable_from']), (confirmed['fact_id'], confirmed['usable_from']))
        self.assertTrue(confirmed['confirmed_without_supplier'])
        self.assertEqual(confirmed['confirmation_version'], self.comparison.version_id)
        snapshots = field_event_stream(j)
        self.assertEqual(snapshots.report_period.iloc[-1], '2024q1')

    def test_real_change_new_origin_and_future_append_invariance(self):
        new = cell(self.comparison, -42, origin='official_filing', column='comparative')
        j = self.history([new])
        old = self.history([])
        pd.testing.assert_frame_equal(
            j.loc[j.disclosure_date.lt('2025-03-17')].reset_index(drop=True), old, check_dtype=False
        )
        event = j.loc[j.field.eq('net_profit') & j.disclosure_date.eq('2025-03-17')].iloc[0]
        p = json.loads(event.source)
        self.assertEqual(
            (event.action, event.value, p['source_type'], p['supplier_version_id']),
            ('revision', -42, 'official_filing', None),
        )
        self.assertEqual(p['usable_from'], available_time('2025-03-17').isoformat())
        self.assertIsNotNone(p['supersedes_fact_id'])

    def test_different_same_day_amounts_and_unassigned_notices_remain_blocked(self):
        other = statement(day='2025-03-17', version='filing-d')
        first = cell(self.comparison, -12, origin='official_filing', column='comparative')
        second = cell(other, 0, origin='official_filing', column='comparative')
        j = self.history([first, second])
        event = j.loc[j.disclosure_date.eq('2025-03-17') & j.field.eq('net_profit')].iloc[0]
        self.assertEqual(event.status, 'same_day_field_conflict')
        self.assertTrue(pd.isna(event.value))
        unknown = cell(
            other, None, version_id=None, admission_class='C', reason='unresolved_correction_notice'
        )
        j = self.history([first, unknown])
        self.assertEqual(j.loc[j.field.eq('net_profit')].iloc[-1].status, 'unresolved_correction_notice')

    def test_first_official_only_evidence_does_not_backfill_raw_history(self):
        signed = cell(self.comparison, 0, origin='official_filing', column='comparative')
        raw = raw_table(self.first)
        cells = pd.DataFrame([signed])
        j = compile_journal(raw, cells, set())
        before = compile_journal(raw, cells.iloc[0:0], set())
        pd.testing.assert_frame_equal(
            j.loc[j.disclosure_date.lt('2025-03-17')].reset_index(drop=True), before, check_dtype=False
        )
        self.assertFalse(before.status.eq('valid').any())
        self.assertEqual(field_event_stream(j).usable_from.min(), available_time('2025-03-17'))
        self.assertEqual(j.loc[j.status.eq('valid')].iloc[0].value, 0)

    def test_field_scope_units_and_period_are_independent_gates(self):
        fact = cell(
            self.first, -12, version_id=None, reason='no_supplier_disclosure_version', admission_class='C'
        )
        doc = dict(
            symbol=self.first.stock_code,
            day='2024-03-01',
            source_url=fact['source_url'],
            document_sha256=fact['document_sha256'],
            status='labelled_stock_code',
            filing_period='2023q4',
            kind='report',
            received_at=None,
            read_at='2026-01-01T00:00:00Z',
        )
        for change in [
            dict(scope='parent'),
            dict(original_unit='unknown'),
            dict(report_period='2023q3'),
            dict(currency='USD'),
            dict(period_basis='single_quarter'),
        ]:
            with self.subTest(change=change):
                t = prepare_checks(pd.DataFrame([fact | change]), {'documents': [doc]})
                self.assertEqual(t.iloc[0].reason, 'incomparable_filing_column')
        t = prepare_checks(pd.DataFrame([fact]), {'documents': [doc | {'status': 'issuer_code_conflict'}]})
        self.assertEqual(t.iloc[0].admission_class, 'C')
        good = prepare_checks(pd.DataFrame([fact]), {'documents': [doc]}).iloc[0]
        self.assertIsNone(good.supplier_version_id)
        self.assertEqual((good.source_type, good.admission_class), ('official_filing', 'B'))

    def test_raw_flag_alone_does_not_make_a_revision(self):
        raw = statement(day='2025-03-17', version='new', net_profit=-34)
        raw.if_adjusted = 1
        j = self.history([], additional_raw=[raw])
        e = j.loc[j.field.eq('net_profit') & j.disclosure_date.eq('2025-03-17')].iloc[0]
        self.assertEqual((e.action, e.status), ('raw_only', 'unverified_version'))
        self.assertTrue(pd.isna(e.value))

    def test_changed_printed_units_preserve_only_the_precision_available_at_each_date(self):
        p = cell(self.first, 1234567.89, display_step_cny='0.01')
        base, _ = resolve_fact(None, None, 1234567.89, p, False, '2024-03-01')
        coarse = cell(
            self.comparison, 1234600, original_unit='万元', display_step_cny='100', column='comparative'
        )
        confirmed, action = resolve_fact(base, base, 1234600, coarse, False, '2025-03-17')
        self.assertEqual((confirmed[0], action), (1234567.89, 'same_value_confirmation'))
        self.assertEqual(confirmed[1]['fact_id'], base[1]['fact_id'])
        rounded, _ = resolve_fact(None, None, 1234600, coarse, False, '2024-03-01')
        precise, action = resolve_fact(rounded, rounded, 1234567.89, p, False, '2025-03-17')
        self.assertEqual(
            (action, precise[1]['usable_from']),
            ('precision_refinement', available_time('2025-03-17').isoformat()),
        )
        fact, _ = resolve_fact(base, base, 1234600, coarse | {'display_step_cny': None}, False, '2025-03-17')
        self.assertEqual(fact, 'display_precision_unconfirmed')
