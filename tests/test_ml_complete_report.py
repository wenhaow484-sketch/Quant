"""Aggregate report fixtures never write or impersonate a final publication."""
from copy import deepcopy
import csv
import json
from pathlib import Path
import unittest

from quant_core.legacy_campaigns.ml_complete_report import FACTORS, POOLS, render_report, validate_report_inputs


def fixture(zero=False):
    rows, coverage = [], []
    for pool in POOLS:
        for factor in FACTORS:
            record = dict(pool=pool, factor=factor, denominator=0 if zero else 10,
                          before=0 if zero else 6, after=0 if zero else 8,
                          added=0 if zero else 4, exited=0 if zero else 2, corrected=0 if zero else 2,
                          net=0 if zero else 2, local_stage=0 if zero else 3, after_targeted_review=0 if zero else 1)
            coverage.append(record)
            for month in ('2022-01', '2022-02'):
                row = {key: value // 2 if isinstance(value, int) else value for key, value in record.items()
                       if key not in ('local_stage', 'after_targeted_review')}
                rows.append(dict(month=month, **row))
    summary = dict(stage='complete', version='ml_complete_v9', months=2, baseline='a'*64, panel='b'*64,
                   coverage=coverage, common_remaining=[], thresholds={},
                   requests=dict(pdf_http=10, panda_business=2, security_id='DO NOT LEAK'))
    for pool in POOLS:
        summary['common_remaining'] += [dict(pool=pool, reason='formula_undefined', days=0 if zero else 1),
                                        dict(pool=pool, reason='external_source_blocked', days=0 if zero else 1)]
        summary['thresholds'][pool] = dict(to_95=0 if zero else 2, to_99=0 if zero else 2,
                                          conditional_max=0 if zero else 9, remaining_after_known_limits=0 if zero else 1)
    return summary, rows


class CompleteReportTests(unittest.TestCase):
    def test_recomputes_percentages_and_keeps_exits_corrections_and_stages_distinct(self):
        summary, rows = fixture()
        summary['coverage'][0]['coverage_pct'] = 999
        text = render_report(summary, rows)
        self.assertIn('| Size | 6 | 8 | 60.00% | 80.00% | +20.00 | 4 | 2 | +2 | 2 |', text)
        self.assertIn('| Size | 3 | 1 |', text)
        self.assertIn('只有取得相应证据后', text)
        self.assertNotIn('DO NOT LEAK', text)
        self.assertNotIn('999', text)

    def test_zero_denominator_is_not_a_zero_percent_claim(self):
        summary, rows = fixture(zero=True)
        text = render_report(summary, rows)
        self.assertIn('无合格样本', text)
        self.assertNotIn('0.00%', text)

    def test_rejects_local_stage_duplicates_tampering_and_non_deduplicated_limits(self):
        summary, rows = fixture()
        variants = []
        local = deepcopy(summary); local['stage'] = 'local_audit'; variants.append((local, rows))
        variants.append((summary, rows + [rows[0]]))
        bad = deepcopy(rows); bad[0]['after'] += 1; variants.append((summary, bad))
        bad = deepcopy(summary); bad['common_remaining'].append(bad['common_remaining'][0]); variants.append((bad, rows))
        bad = deepcopy(summary); bad['thresholds']['all']['to_99'] += 1; variants.append((bad, rows))
        for version, monthly in variants:
            with self.subTest(), self.assertRaises(ValueError):
                render_report(version, monthly)

    def test_local_real_aggregate_schema_on_memory_copy_is_consistent(self):
        # This only exercises the real 70-month input schema. It is intentionally
        # a memory-only simulated final envelope and is never exported or published.
        root = Path(__file__).resolve().parents[1] / 'docs'
        summary = json.loads((root / 'ml_complete_v9_local_summary.json').read_text(encoding='utf-8'))
        with (root / 'ml_complete_v9_local_monthly.csv').open(encoding='utf-8', newline='') as handle:
            rows = list(csv.DictReader(handle))
        with self.assertRaises(ValueError):
            validate_report_inputs(summary, rows)
        summary = deepcopy(summary)
        summary.update(stage='complete', requests={})
        _, _, months = validate_report_inputs(summary, rows)
        self.assertEqual(len(months), 70)


if __name__ == '__main__':
    unittest.main()
