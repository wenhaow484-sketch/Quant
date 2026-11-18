"""Diagnostic pilot selection and per-day historical role precedence."""
import unittest

import duckdb

from quant_core.profit_pilot_queue import ROLES, historical_components, select_baseline


class ProfitPilotQueueTests(unittest.TestCase):
    def test_selection_is_eligible_day_weighted_and_ignores_recovered_gaps(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            con.execute('''CREATE TABLE gaps AS SELECT sid security_id,sid stock_code,day::DATE trade_date,
                DATE '2020-12-31' report_period,eligible price_volume_valid,reason,disposition FROM (VALUES
                ('A','2021-05-01',true,'parent_ttm_incomplete','evidence_unresolved'),
                ('A','2021-05-01',true,'recovered','recovered'),
                ('A','2021-05-02',true,'consolidated_ttm_incomplete','evidence_unresolved'),
                ('B','2021-05-01',true,'parent_ttm_incomplete','evidence_unresolved'),
                ('B','2021-05-02',false,'parent_ttm_incomplete','evidence_unresolved'),
                ('B','2021-05-03',false,'parent_ttm_incomplete','evidence_unresolved'),
                ('C','2021-05-01',true,'nonpositive_equity','formula_undefined'))
                v(sid,day,eligible,reason,disposition)''')
            select_baseline(con,1)
            self.assertEqual(con.execute('SELECT security_id,eligible_days,all_days FROM pilot_selection').fetchall(),
                             [('A',2,2)])

    def components(self, con, *, prior_period=False, repaired=False):
        con.execute('''CREATE TABLE financial_inputs AS SELECT 0 ord,'A' security_id,'A' stock_code,
            DATE '2021-05-06' trade_date,DATE '2021-03-31' report_period,true price_volume_valid,
            NULL::DOUBLE parent_profit_ttm_cny,NULL::DOUBLE consolidated_profit_ttm_cny''')
        con.execute('CREATE TABLE pilot_selection AS SELECT security_id,report_period FROM financial_inputs')
        con.execute('CREATE TABLE pure_profit_days AS SELECT *,true parent_gap,true net_gap FROM financial_inputs')
        role_values=','.join(f'4::DOUBLE {role}' for role in ROLES)
        con.execute('CREATE TABLE context AS SELECT ord,security_id,stock_code,trade_date,report_period,'+role_values+' FROM financial_inputs')
        if prior_period:
            con.execute("UPDATE context SET report_period=DATE '2020-12-31'")
        con.execute('CREATE TABLE amount_delta AS SELECT * FROM context WHERE false')
        flags=[]
        for role in ROLES:
            flag='ttm_net0' if role=='net0' else role
            flags += [f'{str(repaired and role=="net0").lower()} c_{flag}',f'15::DOUBLE n_{flag}',f'NULL::DOUBLE old_{role}']
        con.execute('CREATE TABLE repair_amounts AS SELECT ord,security_id,stock_code,trade_date,report_period,'+
                    ','.join(flags)+' FROM financial_inputs')
        historical_components(con)

    def test_cross_main_period_context_is_not_reused(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.components(con,prior_period=True)
            self.assertEqual(con.execute('SELECT parent0,parent0_source FROM month_components').fetchall(),[(None,'missing')])

    def test_ttm_net0_repair_wins_without_using_cash_profit_flag(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.components(con,repaired=True)
            self.assertEqual(con.execute('SELECT net0,net0_source,parent0 FROM month_components').fetchall(),
                             [(15.0,'v9_repair',4.0)])
            con.execute('UPDATE repair_amounts SET n_ttm_net0=NULL')
            historical_components(con)
            self.assertEqual(con.execute('SELECT net0,net0_source FROM month_components').fetchall(),
                             [(None,'v9_repair')])

    def test_duplicate_historical_snapshots_are_rejected(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            self.components(con)
            con.execute('INSERT INTO context FROM context')
            with self.assertRaisesRegex(ValueError,'Duplicate'):
                historical_components(con)


if __name__=='__main__':
    unittest.main()
