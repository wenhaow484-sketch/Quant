"""Coverage adds, withdrawals and value corrections on isolated DuckDB views."""

import unittest

import duckdb

from quant_core.ml_complete_coverage_stats import coverage_rows
from quant_core.ml_coverage_panel import GROUPS
from quant_core.ml_finance_panel import FEATURE_NAMES


class CoverageStatsTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        columns = ','.join(name + ' DOUBLE' for name in FEATURE_NAMES.values())
        for name in ('b', 'a'):
            self.con.execute(f'CREATE TEMP TABLE {name}(file_row_number BIGINT,price_volume_valid BOOLEAN,{columns})')

    def add(self, index, before, after, eligible=True):
        for name, values in (('b', before), ('a', after)):
            row = [index, eligible] + [values.get(key, 1.0) for key in FEATURE_NAMES]
            self.con.execute(f'INSERT INTO {name} VALUES (' + ','.join('?' for _ in row) + ')', row)

    def rows(self):
        return {(row['pool'], row['factor']): row for row in coverage_rows(self.con)}

    def test_simultaneous_add_exit_and_multiple_changes_count_joint_row_once(self):
        self.add(0, {'ep': None}, {'ep': -2.0})             # added, negative earnings valid
        self.add(1, {'bp': 1.0}, {'bp': float('nan')})     # exited
        self.add(2, {'ep': 1.0, 'bp': 1.0}, {'ep': -1.0, 'bp': 2.0})  # one joint correction
        self.add(3, {'ep': 0.0}, {'ep': 0.0})             # valid zero unchanged
        self.add(4, {'ep': float('inf')}, {'ep': None})    # invalid in both
        self.add(5, {'ep': None}, {'ep': 3.0}, eligible=False)
        rows = self.rows()
        self.assertEqual(len(rows), 2 * len(GROUPS))
        for group in ('valuation', 'all_eight'):
            expected = dict(before=3, after=3, added=1, exited=1, corrected=1,
                            unchanged=1, net=0, denominator=5, unresolved=2, to_95=2, to_99=2)
            row = rows['price_volume', group]
            self.assertEqual({key: row[key] for key in expected}, expected)
            all_row = rows['all', group]
            self.assertEqual((all_row['denominator'], all_row['added'], all_row['after'], all_row['net']), (6, 2, 4, 1))
        ep = rows['price_volume', 'ep']
        self.assertEqual((ep['before'], ep['after'], ep['added'], ep['exited'], ep['corrected'], ep['unchanged']),
                         (3, 4, 1, 0, 1, 2))
        self.assertEqual(rows['price_volume', 'financial_four']['unchanged'], 5)
        for row in rows.values():
            self.assertEqual(row['before'], row['exited'] + row['corrected'] + row['unchanged'])
            self.assertEqual(row['after'], row['added'] + row['corrected'] + row['unchanged'])
            self.assertEqual(row['after'] - row['before'], row['net'])

    def test_exact_numeric_correction_is_not_hidden_by_tolerance_or_signed_zero(self):
        self.add(0, {'ep': 1.0}, {'ep': 1.0 + 2 ** -52})
        self.add(1, {'ep': -0.0}, {'ep': 0.0})
        row = self.rows()['all', 'ep']
        self.assertEqual((row['corrected'], row['unchanged']), (1, 1))

    def test_empty_denominator_and_nonfinite_values(self):
        for row in coverage_rows(self.con):
            self.assertTrue(all(row[key] == 0 for key in ('denominator', 'before', 'after', 'added',
                'exited', 'corrected', 'unchanged', 'net', 'unresolved', 'to_95', 'to_99')))
        self.add(0, {'ep': float('-inf')}, {'ep': 0.0}, eligible=False)
        rows = self.rows()
        self.assertEqual(rows['all', 'ep']['added'], 1)
        self.assertEqual(rows['price_volume', 'ep']['denominator'], 0)

    def test_fixed_pool_and_safe_view_names(self):
        self.add(0, {}, {})
        with self.assertRaises(ValueError):
            coverage_rows(self.con, before='b; SELECT 1')
        self.con.execute('UPDATE a SET price_volume_valid=false')
        with self.assertRaisesRegex(ValueError, 'same price-volume pool'):
            coverage_rows(self.con)

    def test_thresholds_use_integer_ceiling(self):
        for index in range(101):
            self.add(index, {'ep': None}, {'ep': 0.0 if index < 95 else None})
        row = self.rows()['all', 'ep']
        self.assertEqual((row['after'], row['to_95'], row['to_99']), (95, 1, 5))


if __name__ == '__main__':
    unittest.main()
