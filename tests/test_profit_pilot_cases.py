"""Case closure counts remain on frozen baseline days and reconcile causes."""
import unittest

import duckdb

from quant_core.profit_pilot_cases import aggregate_cases


class ProfitCaseTests(unittest.TestCase):
    def make_days(self,con):
        flags=('parent_gap','net_gap','parent_ttm_added','net_ttm_added','ep_before','ep_after','roe_before','roe_after',
               'roa_before','roa_after','ep_added','roe_added','roa_added','joint_before')
        expressions=','.join(('false' if k.endswith('before') else 'true')+' '+k for k in flags)
        con.execute('''CREATE TABLE case_days AS SELECT 1 rank,'A' security_id,'A' stock_code,DATE '2021-09-30' report_period,
            day::DATE trade_date,complete joint_after,endpoint endpoint_blocked,parent_reason parent_remaining,
            'complete' net_remaining,'batch' parent_route,'original' net_route,'''+expressions+''' FROM(VALUES
            ('2021-11-01',false,false,'no_approved_fy_evidence'),
            ('2021-11-02',false,true,'complete'),
            ('2021-11-03',true,false,'complete')) v(day,complete,endpoint,parent_reason)''')

    def test_remaining_causes_and_sources_reconcile_without_double_counting(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.make_days(con)
            aggregate_cases(con)
            self.assertEqual(con.execute('''SELECT baseline_days,joint_after_days,remaining_days,
                no_approved_fy_evidence_days,asset_equity_endpoint_blocked_days,parent_sources,net_sources FROM pilot_cases''').fetchall(),
                [(3,1,2,1,1,'batch','original')])

    def test_duplicate_baseline_day_is_not_counted_twice(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.make_days(con)
            con.execute('INSERT INTO case_days FROM case_days LIMIT 1')
            with self.assertRaisesRegex(ValueError,'Duplicate'):
                aggregate_cases(con)

    def test_already_complete_day_cannot_enter_pure_profit_baseline(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.make_days(con)
            con.execute('UPDATE case_days SET joint_before=true')
            with self.assertRaisesRegex(ValueError,'already complete'):
                aggregate_cases(con)


if __name__=='__main__':
    unittest.main()
