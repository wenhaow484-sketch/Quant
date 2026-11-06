import unittest

from quant_core.financial_cutoff_audit import (
    FAIL,
    PASS,
    UNKNOWN,
    asof_value,
    boundaries,
    compare_filings,
    latest_check,
    request_plan,
)


FIELD = 'is_n_income'
CODE = '600001.SH'
PERIOD = '2023q4'


def row(day, value, flag=0, period=PERIOD):
    return dict(symbol=CODE, quarter=period, date=day.replace('-', ''), if_adjusted=flag, is_n_income=value)


def paper(day, amount, kind):
    return dict(
        day=day,
        event=kind,
        amount_cny=amount,
        filing_period=PERIOD,
        column='comparative' if 'comparative' in kind else 'current',
        pdf_page=2,
        pdf_sha256='fixture',
        original_unit='元',
        currency='CNY',
        scope='consolidated',
        period_basis='ytd',
        title='synthetic',
        source_url='fixture',
    )


class FinancialCutoffAuditTests(unittest.TestCase):
    def setUp(self):
        self.first = paper('2024-03-01', -12, 'first')
        self.change = paper('2024-04-05', 0, 'corrected_report')
        self.old = row(self.first['day'], -12)
        self.new = row(self.change['day'], 0)
        self.events = [self.first, self.change]

    def test_calendar_boundaries_and_paired_controls(self):
        self.assertEqual(boundaries('2024-03-01'), ['2024-02-29', '2024-03-01', '2024-03-02', '2024-03-08'])
        cfg = dict(
            later='2024-06-28',
            cases=[dict(symbol=CODE, quarter=PERIOD, field='net_profit', events=self.events)],
        )
        queries = [t['params'] for t in request_plan(cfg) if t['params']['symbol'] == CODE]
        for cutoff in (None, '20240229', '20240301', '20240404', '20240405', '20240406', '20240628'):
            pair = [p for p in queries if p.get('date') == cutoff]
            self.assertEqual([p['is_latest'] for p in pair], [False, True])
            self.assertEqual(pair[0] | dict(is_latest=True), pair[1])
        self.assertEqual(asof_value(self.events, FIELD, '2024-02-29', [])[0], PASS)
        self.assertEqual(
            asof_value(self.events, FIELD, '2024-02-29', [self.old]), (FAIL, 'returned_date_after_cutoff')
        )

    def test_new_amount_stamped_with_old_day_even_alongside_correct_old_value(self):
        leaked = self.old | {FIELD: 0}
        for rows in ([leaked], [leaked, self.old], [self.new], [self.new, {'date': None}]):
            self.assertEqual(
                asof_value(self.events, FIELD, '2024-04-04', rows), (FAIL, 'critical_future_revision_value')
            )
        self.assertEqual(asof_value(self.events, FIELD, '2024-04-04', [self.old])[0], PASS)
        self.assertEqual(asof_value(self.events, FIELD, '2024-04-05', [self.old, self.new])[0], PASS)

    def test_null_old_and_zero_are_distinct_at_correction(self):
        for rows, outcome in [
            ([], UNKNOWN),
            ([self.new | {FIELD: None}], UNKNOWN),
            ([self.old], FAIL),
            ([self.new], PASS),
        ]:
            self.assertEqual(asof_value(self.events, FIELD, self.change['day'], rows)[0], outcome)

    def test_selects_maximum_within_period_and_cutoff(self):
        newer_period = row('2024-04-02', 5, period='2024q1')
        self.assertEqual(latest_check([self.old, newer_period], [self.old, newer_period])[0], PASS)
        self.assertEqual(latest_check([self.old, newer_period], [self.new, newer_period])[0], FAIL)
        self.assertEqual(latest_check([self.old, self.new, newer_period], [self.new])[0], FAIL)
        self.assertEqual(latest_check([self.old, self.new], [self.old])[0], FAIL)
        self.assertEqual(latest_check([self.old, self.new], [self.new])[0], PASS)

    def test_ties_and_empty_pair_do_not_prove_version_order(self):
        conflict = self.new | {FIELD: 17}
        self.assertEqual(
            latest_check([self.new, conflict], [conflict]), (UNKNOWN, 'max_date_matched_but_tie_unordered')
        )
        self.assertEqual(latest_check([self.new], [self.new, self.new])[0], FAIL)
        self.assertEqual(latest_check([], [])[0], UNKNOWN)

    def test_delay_and_absent_comparison_leave_separate_findings(self):
        comparison = paper('2024-05-09', 0, 'unchanged_comparative')
        case = dict(symbol=CODE, quarter=PERIOD, field='net_profit', events=[*self.events, comparison])
        cfg = dict(later='2024-06-28', cases=[case])
        responses = {}
        for task in request_plan(cfg):
            p = task['params']
            if p['symbol'] != CODE:
                continue
            cutoff = p.get('date', '20240629')
            rows = [r for r, appears in [(self.old, '20240302'), (self.new, '20240406')] if appears <= cutoff]
            if p['is_latest']:
                rows = rows[-1:]
            responses[task['id']] = dict(
                id=task['id'], params=p, rows=rows, raw='fixture', fetched_at='2024-06-29T02:00:00+00:00'
            )
        _, checks = compare_filings([case], responses, cfg['later'])
        by_test = lambda name: [(r['verdict'], r['reason']) for r in checks if r['test'] == name]
        self.assertEqual(set(by_test('B_first_amount')), {(PASS, 'first_matching_sample_D+1')})
        self.assertEqual(set(by_test('D_revised_amount_first_sample')), {(PASS, 'first_matching_sample_D+1')})
        self.assertEqual(
            by_test('F_comparison_has_own_dated_amount'), [(FAIL, 'no_matching_comparative_row')]
        )
        self.assertEqual(set(by_test('C_before_revision')), {(PASS, 'known_amount_returned')})


if __name__ == '__main__':
    unittest.main()
