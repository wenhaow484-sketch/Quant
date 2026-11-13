"""New-main report component requests use actual dated missing roles only."""
import unittest

import duckdb

from quant_core.ml_complete_new_clocks import association_segments, reconstruct_month
from quant_core.ml_coverage_queue import ROLES


class NewClockNeedsTests(unittest.TestCase):
    def query(self, factor, period='2021-03-31', *, known=(), final=False, disposition='evidence_unresolved',
              kind='general_only', alias=False):
        amounts = [*ROLES, 'parent_final', 'net_final', 'cash_net']
        values = ','.join(f'{1 if key in known or final and key.endswith("_final") else "NULL"}::DOUBLE {key}' for key in amounts)
        with duckdb.connect(config={'threads': 2, 'memory_limit': '128MB'}) as con:
            sid = 'SZSE:300114' if alias else '000001.SZ'
            con.execute(f'''CREATE TABLE delta AS SELECT 0 ord,'{sid}' security_id,'000001.SZ' stock_code,
                DATE '2021-05-06' trade_date,DATE '2021-05-06' signal_day,DATE '{period}' report_period,
                DATE '2021-04-30' first_disclosure,'{kind}' kind,'proof' new_clock,{values}''')
            con.execute('''CREATE TABLE gaps AS SELECT ord,security_id,stock_code,trade_date,
                true price_volume_valid,? factor,? disposition,1 mask FROM delta''', [factor, disposition])
            reconstruct_month(con)
            return con.execute('SELECT role,term,part FROM new_needs ORDER BY role').fetchall()

    def test_ttm_requires_exact_current_prior_and_prior_annual_roles(self):
        rows = self.query('ep', known=('parent0',))
        self.assertEqual([(role, str(part)) for role, _, part in rows],
                         [('parent4', '2020-03-31'), ('parent_fy', '2020-12-31')])
        self.assertEqual(self.query('ep', final=True), [])

    def test_annual_ttm_never_requests_prior_components(self):
        rows = self.query('roa_ttm', period='2020-12-31', known=('assets', 'assets_py'))
        self.assertEqual([row[0] for row in rows], ['net0'])

    def test_cash_profit_uses_cash_net_and_financial_revenue_stays_excluded(self):
        self.assertEqual(self.query('cash_profit', known=('net0', 'ocf'))[0][0], 'net0')
        self.assertEqual(self.query('cash_profit', known=('cash_net', 'ocf')), [])
        self.assertEqual(self.query('revenue_yoy', kind='bank'), [])
        self.assertEqual(len(self.query('ep', kind='bank')), 3)

    def test_formula_exclusions_and_separately_audited_alias_create_no_needs(self):
        self.assertEqual(self.query('ep', disposition='formula_undefined'), [])
        self.assertEqual(self.query('ep', alias=True), [])

    def test_association_segments_preserve_holes_deduplicate_and_exclude_old_days(self):
        with duckdb.connect(config={'threads': 2, 'memory_limit': '128MB'}) as con:
            con.execute('''CREATE TABLE opportunities AS SELECT 'doc' id,'000001.SZ' stock_code,
                DATE '2020-12-31' report_period,'general_only' kind,'profit' term,
                DATE '2020-12-31' part,day::DATE signal_day,eligible price_volume_valid,1 mask
                FROM (VALUES ('2021-05-01',true),('2021-05-01',true),('2021-05-02',true),
                    ('2021-05-04',true),('2021-05-05',false)) v(day,eligible)''')
            con.execute('''CREATE TABLE prior_links AS SELECT id,stock_code,report_period,kind,term,part,
                DATE '2021-05-02' lo,DATE '2021-05-02' hi FROM opportunities LIMIT 1''')
            association_segments(con)
            rows = con.execute('SELECT lo,hi,weight,joint_weight FROM new_association_links ORDER BY lo').fetchall()
            self.assertEqual([(str(lo), str(hi), n, j) for lo, hi, n, j in rows],
                             [('2021-05-01', '2021-05-01', 1, 1), ('2021-05-04', '2021-05-05', 1, 1)])


if __name__ == '__main__':
    unittest.main()
