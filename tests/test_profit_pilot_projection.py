"""Sparse FY projections preserve V9 admission and old factor values."""
import unittest

import duckdb

from quant_core.ml_finance_panel import FEATURE_NAMES
from quant_core.profit_pilot_projection import coverage_summary, project_month


class ProfitProjectionTests(unittest.TestCase):
    def setUp(self):
        self.con=duckdb.connect(config={'threads':2,'memory_limit':'128MB'})
        self.addCleanup(self.con.close)
        c=self.con
        c.execute('''CREATE TABLE financial_inputs AS SELECT 0 ord,'A' security_id,'A' stock_code,
            DATE '2021-05-06' trade_date,DATE '2021-03-31' report_period,DATE '2021-04-30' first_disclosure,
            'general_only' kind,true price_volume_valid,NULL::DOUBLE parent_profit_ttm_cny,
            NULL::DOUBLE consolidated_profit_ttm_cny,100::DOUBLE vendor_positive_market_cap_cny,
            200::DOUBLE parent_equity_end_cny,100::DOUBLE parent_equity_prior_end_cny,
            400::DOUBLE assets_end_cny,200::DOUBLE assets_prior_end_cny''')
        fields=','.join(('NULL' if key in ('ep','parent_roe_ttm','roa_ttm') else '1')+'::DOUBLE '+col
                        for key,col in FEATURE_NAMES.items())
        c.execute('CREATE TABLE model_features AS SELECT ord,security_id,stock_code,trade_date,price_volume_valid,'+fields+' FROM financial_inputs')
        c.execute('''CREATE TABLE pilot_components AS SELECT *,true baseline_pure_profit_day,
            10::DOUBLE parent0,NULL::DOUBLE parent_fy,3::DOUBLE parent4,
            10::DOUBLE net0,NULL::DOUBLE net_fy,3::DOUBLE net4 FROM financial_inputs''')
        c.execute('''CREATE TABLE context AS SELECT ord,security_id,stock_code,trade_date,report_period,
            true timely,true read_current,false parent_block,false equity_block,DATE '2021-04-30' h0_tick FROM financial_inputs''')
        c.execute('''CREATE TABLE amount_delta AS SELECT ord,security_id,stock_code,trade_date,report_period,
            first_disclosure,NULL::VARCHAR new_clock FROM financial_inputs WHERE false''')
        c.execute('CREATE TABLE top50 AS SELECT 1 rank,security_id,report_period FROM financial_inputs')
        c.execute('''CREATE TABLE gaps AS SELECT f.ord,f.security_id,f.stock_code,f.trade_date,f.report_period,x.*
            FROM financial_inputs f CROSS JOIN(VALUES ('ep','parent_ttm_incomplete','evidence_unresolved'),
            ('parent_roe_ttm','parent_ttm_incomplete','evidence_unresolved'),
            ('roa_ttm','consolidated_ttm_incomplete','evidence_unresolved')) x(factor,reason,disposition)''')
        c.execute('''CREATE TABLE approved_fy AS SELECT 'A' sid,DATE '2020-12-31' part,term,DATE '2021-04-01' pub,
            NULL::DATE last_day,20::DOUBLE amt,'annual_profit_dated_package' route,'located-page' witness
            FROM (VALUES ('parent_profit'),('profit')) x(term)''')
        c.execute('''CREATE TABLE pieces(security_id VARCHAR,period DATE,tick DATE,role VARCHAR,
            compatible BOOLEAN,amount DOUBLE,pub DATE,route VARCHAR,starts DATE)''')
        c.execute('CREATE TABLE guards9(security_id VARCHAR,period DATE,pub DATE,wide BOOLEAN)')

    def test_formula_and_all_eight_increment_reconcile_on_identical_keys(self):
        project_month(self.con)
        rows=self.con.execute('SELECT factor,numerator,denominator,new_value,is_top50,is_pure FROM profit_factor_changes ORDER BY factor').fetchall()
        self.assertEqual(rows,[('ep',27.0,100.0,.27,True,True),('parent_roe_ttm',27.0,150.0,.18,True,True),
                               ('roa_ttm',27.0,300.0,.09,True,True)])
        counts,_=coverage_summary(self.con,'2021-05')
        joint=next(r for r in counts if r['pool']=='price_volume' and r['factor']=='all_eight')
        self.assertEqual((joint['before'],joint['after'],joint['added'],joint['exited']),(0,1,1,0))
        self.assertEqual(self.con.execute('SELECT current_amount,fy_amount,prior_amount FROM profit_amount_updates').fetchall(),
                         [(10.0,20.0,3.0),(10.0,20.0,3.0)])

    def test_dates_expiry_and_unknown_routes_cannot_project(self):
        for update in ["pub=DATE '2021-05-06'","last_day=DATE '2021-05-05'","route='unapproved'","witness='' "]:
            with self.subTest(update=update):
                self.con.execute('BEGIN')
                self.con.execute('UPDATE approved_fy SET '+update)
                project_month(self.con)
                self.assertEqual(self.con.execute('SELECT count(*) FROM profit_factor_changes').fetchall()[0][0],0)
                self.con.execute('ROLLBACK')

    def test_v9_guard_and_parent_block_and_equity_block_remain_effective(self):
        self.con.execute('UPDATE context SET parent_block=true')
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT factor FROM profit_factor_changes').fetchall(),[('roa_ttm',)])
        self.con.execute('UPDATE context SET parent_block=false,equity_block=true')
        project_month(self.con)
        self.assertEqual(set(r[0] for r in self.con.execute('SELECT factor FROM profit_factor_changes').fetchall()),{'ep','roa_ttm'})
        self.con.execute("INSERT INTO guards9 VALUES ('A',DATE '2020-12-31',DATE '2021-04-20',true)")
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM profit_factor_changes').fetchall()[0][0],0)

    def test_pieces_compatibility_amount_version_and_same_day_conflict(self):
        self.con.execute("INSERT INTO pieces VALUES ('A',DATE '2021-03-31',DATE '2021-04-30','parent_fy',true,99,DATE '2021-04-10','same_day_amount_conflict',DATE '2021-04-10')")
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT factor FROM profit_factor_changes').fetchall(),[('roa_ttm',)])

    def test_missing_denominators_and_existing_values_are_preserved(self):
        self.con.execute('UPDATE financial_inputs SET parent_equity_prior_end_cny=NULL,assets_prior_end_cny=-1')
        self.con.execute('UPDATE model_features SET parent_earnings_yield_ttm=.123')
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM profit_factor_changes').fetchall()[0][0],0)
        self.assertEqual(self.con.execute('SELECT parent_earnings_yield_ttm FROM profit_projected_features').fetchall(),[(.123,)])

    def test_conflicting_approved_amounts_stop_projection(self):
        self.con.execute("INSERT INTO approved_fy SELECT sid,part,term,pub,last_day,21,route,'other-page' FROM approved_fy WHERE term='profit'")
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            project_month(self.con)

    def test_batch_precedence_and_original_dependent_joint_classification(self):
        self.con.execute("INSERT INTO approved_fy SELECT sid,part,term,pub,last_day,amt,'reviewed-original','extra-page' FROM approved_fy WHERE term='parent_profit'")
        project_month(self.con,original_routes=('reviewed-original',))
        self.assertEqual(self.con.execute("SELECT category,has_batch,has_original FROM profit_amount_updates WHERE family='parent'").fetchall(),
                         [('batch',True,True)])
        _,classes=coverage_summary(self.con,'2021-05')
        self.assertIn(('all_eight',True,True,'batch',1,1),classes)
        self.con.execute("UPDATE approved_fy SET route='reviewed-original' WHERE term='profit'")
        project_month(self.con,original_routes=('reviewed-original',))
        _,classes=coverage_summary(self.con,'2021-05')
        self.assertIn(('all_eight',True,True,'original',1,1),classes)

    def test_mismatched_frozen_identity_is_rejected(self):
        self.con.execute("UPDATE model_features SET stock_code='OTHER'")
        with self.assertRaisesRegex(ValueError,'exact frozen keys'):
            project_month(self.con)


if __name__=='__main__':
    unittest.main()
