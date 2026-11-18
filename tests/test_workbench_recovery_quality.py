"""Synthetic checks for monthly recovery and overlap between missing factors."""
import unittest
from dataclasses import dataclass
from quant_core.workbench_recovery_quality import finance_month


@dataclass
class Item:
    key: str


class RecoveryWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.previous = dict(dates=['2022-01-04', '2022-01-05'], totals=[0, 3])
        self.items = [Item('ep'), Item('roa_ttm')]
        self.expected = {k: dict(denominator=3, after=n)
                         for k,n in [('ep', 2), ('roa_ttm', 1), ('all_eight', 1)]}
        self.counts = [('2022-01-05', 'ep', 'parent_ttm_incomplete', 1),
                       ('2022-01-05', 'roa_ttm', 'asset_endpoint_missing', 2)]

    def test_distinct_missing_days_and_empty_pool(self):
        daily, stats = finance_month(self.previous, self.counts, 2, self.expected, self.items)
        self.assertEqual(stats['joint'], 1)
        self.assertEqual(daily['factors']['ep'][0], {'ok':0, 'why':{}})
        self.assertEqual(daily['factors']['roa_ttm'][1], {'ok':1, 'why':{'asset_endpoint_missing':2}})

    def test_reject_mismatched_intersection_or_month(self):
        with self.assertRaisesRegex(ValueError, 'Monthly coverage'):
            finance_month(self.previous, self.counts, 3, self.expected, self.items)
        with self.assertRaisesRegex(ValueError, 'Unmatched'):
            finance_month(self.previous, [('2022-02-01', 'ep', 'missing', 1)], 2, self.expected, self.items)
