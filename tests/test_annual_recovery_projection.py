"""FY/companion overlays obey exact roles, scopes, clocks and old-value gates."""
import unittest
import duckdb
from quant_core.annual_recovery_projection import project_month
from quant_core.ml_finance_panel import FEATURE_NAMES


class AnnualProjectionTests(unittest.TestCase):
    def setUp(self):
        c=self.con=duckdb.connect(config={'threads':2,'memory_limit':'128MB'});self.addCleanup(c.close)
        c.execute('''CREATE TABLE financial_inputs AS SELECT 0 ord,'A' security_id,'A' stock_code,
          DATE '2021-05-06' trade_date,DATE '2021-03-31' report_period,DATE '2021-04-30' first_disclosure,
          true price_volume_valid,'general_only' kind,100::DOUBLE vendor_positive_market_cap_cny,
          NULL::DOUBLE parent_profit_ttm_cny,NULL::DOUBLE consolidated_profit_ttm_cny,
          100::DOUBLE parent_equity_end_cny,NULL::DOUBLE parent_equity_prior_end_cny,
          NULL::DOUBLE assets_end_cny,50::DOUBLE assets_prior_end_cny,
          10::DOUBLE revenue_ytd_cny,NULL::DOUBLE prior_revenue_ytd_cny,30::DOUBLE liabilities_end_cny,
          NULL::DOUBLE consolidated_profit_ytd_cny,6::DOUBLE operating_cashflow_ytd_cny''')
        targets=('ep','parent_roe_ttm','roa_ttm','leverage','revenue_yoy')
        cols=','.join(('NULL' if k in targets else '1')+'::DOUBLE '+v for k,v in FEATURE_NAMES.items())
        c.execute('CREATE TABLE model_features AS SELECT ord,security_id,stock_code,trade_date,price_volume_valid,NULL::BOOLEAN loss_flag,'+cols+' FROM financial_inputs')
        c.execute('''CREATE TABLE month_components AS SELECT *,10::DOUBLE parent0,NULL::DOUBLE parent_fy,
          3::DOUBLE parent4,10::DOUBLE net0,NULL::DOUBLE net_fy,3::DOUBLE net4 FROM financial_inputs''')
        c.execute('''CREATE TABLE context AS SELECT ord,security_id,stock_code,trade_date,report_period,
          DATE '2021-04-30' h0_tick,false parent_block,false equity_block,true read_current,true timely FROM financial_inputs''')
        c.execute('''CREATE TABLE amount_delta AS SELECT ord,security_id,stock_code,trade_date,report_period,
          first_disclosure,NULL::VARCHAR new_clock FROM financial_inputs WHERE false''')
        c.execute('''CREATE TABLE scope AS SELECT 'A' sid,DATE '2020-12-31' part,DATE '2021-03-31' carrier,term
          FROM (VALUES ('parent_profit'),('profit')) x(term)''')
        c.execute('''CREATE TABLE profit_evidence AS SELECT sid,part,term,DATE '2021-04-01' pub,
          NULL::DATE last_day,20::DOUBLE amt,'signed_fy' route,'annual-page' witness FROM scope''')
        c.execute('''CREATE TABLE companion_evidence AS SELECT 'A' sid,DATE '2021-03-31' report_period,
          role,part::DATE part,term,DATE '2021-03-31' carrier,DATE '2021-04-01' pub,NULL::DATE last_day,
      amount::DOUBLE amt,'signed_comparative' route,'located-page' witness,'general_only' AS template,NULL::VARCHAR entity
          FROM (VALUES ('income_py','2020-03-31','revenue',5),('equity_py','2020-03-31','parent_equity',50),
          ('assets','2021-03-31','assets',100)) v(role,part,term,amount)''')
        c.execute('''CREATE TABLE pieces(security_id VARCHAR,period DATE,tick DATE,role VARCHAR,compatible BOOLEAN,
          amount DOUBLE,pub DATE,route VARCHAR,starts DATE,entity VARCHAR,kind VARCHAR)''')
        c.execute('CREATE TABLE guards9(security_id VARCHAR,period DATE,pub DATE,wide BOOLEAN)')
        c.execute('''CREATE TABLE endpoint_blocks(sid VARCHAR,report_period DATE,template VARCHAR,role VARCHAR,
          term VARCHAR,part DATE,amt DECIMAL(32,2),lo DATE,hi DATE,month VARCHAR)''')
        c.execute('''CREATE TABLE gaps AS SELECT f.ord,x.*, 'evidence_unresolved' disposition FROM financial_inputs f
          CROSS JOIN(VALUES ('ep','parent_ttm_incomplete'),('parent_roe_ttm','parent_ttm_incomplete'),
          ('roa_ttm','consolidated_ttm_incomplete'),('revenue_yoy','prior_revenue_missing'),
          ('leverage','dated_assets_missing')) x(factor,reason)''')

    def test_multiple_companions_and_profits_recover_distinct_formulas(self):
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT factor,new_value FROM factor_changes ORDER BY factor').fetchall(),
          [('ep',.27),('leverage',.3),('parent_roe_ttm',.36),('revenue_yoy',1.0),('roa_ttm',.36)])
        self.assertEqual(self.con.execute('SELECT count(*) FROM amount_changes').fetchall(),[(5,)])

    def test_prior_comparative_is_not_prior_year_end_or_wrong_main(self):
        self.con.execute("UPDATE companion_evidence SET part=DATE '2020-12-31' WHERE role='equity_py'")
        self.con.execute("UPDATE companion_evidence SET report_period=DATE '2021-06-30' WHERE role='income_py'")
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT count(*) FROM factor_changes WHERE factor IN ('parent_roe_ttm','revenue_yoy')").fetchall(),[(0,)])
        self.assertEqual(self.con.execute("SELECT reason FROM remaining_reasons WHERE factor='parent_roe_ttm'").fetchall(),[('equity_endpoint_missing',)])

    def test_verified_other_term_from_same_annual_is_tagged(self):
        self.con.execute("DELETE FROM scope WHERE term='profit'")
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT same_report_other_term FROM factor_changes WHERE factor='roa_ttm'").fetchall(),[(True,)])
        self.assertEqual(self.con.execute("SELECT same_report_other_term FROM factor_changes WHERE factor='ep'").fetchall(),[(False,)])

    def test_expired_proof_guard_and_template_never_fill(self):
        self.con.execute("UPDATE profit_evidence SET last_day=DATE '2021-05-05'")
        self.con.execute("UPDATE companion_evidence SET template='bank'")
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM amount_changes').fetchall(),[(0,)])
        self.con.execute("UPDATE profit_evidence SET last_day=NULL")
        self.con.execute("INSERT INTO guards9 VALUES ('A',DATE '2020-12-31',DATE '2021-04-20',true)")
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM factor_changes').fetchall(),[(0,)])

    def test_existing_values_and_conflicting_proofs_are_not_overwritten(self):
        self.con.execute('UPDATE financial_inputs SET parent_profit_ttm_cny=999')
        self.con.execute('UPDATE model_features SET parent_earnings_yield_ttm=.123')
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT parent_earnings_yield_ttm FROM projected_features').fetchall(),[(.123,)])
        self.con.execute("INSERT INTO companion_evidence SELECT sid,report_period,role,part,term,carrier,pub,last_day,amt+1,route,'conflict',template,entity FROM companion_evidence LIMIT 1")
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            project_month(self.con)

    def test_scope_never_extends_to_another_main_report(self):
        self.con.execute("UPDATE scope SET carrier=DATE '2021-06-30'")
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM amount_changes').fetchall(),[(0,)])

    def test_zero_or_negative_numerator_is_valid_but_zero_revenue_base_is_not(self):
        self.con.execute('UPDATE profit_evidence SET amt=-7')
        self.con.execute("UPDATE companion_evidence SET amt=0 WHERE role='income_py'")
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT new_value FROM factor_changes WHERE factor='ep'").fetchall(),[(0.0,)])
        self.assertEqual(self.con.execute("SELECT reason FROM remaining_reasons WHERE factor='revenue_yoy'").fetchall(),[('zero_revenue_base',)])

    def test_cash_denominator_never_changes_ttm_net0_and_flag_is_null_only(self):
        self.con.execute("INSERT INTO companion_evidence VALUES ('A',DATE '2021-03-31','cash_net',DATE '2021-03-31','profit',DATE '2021-03-31',DATE '2021-04-01',NULL,-4,'signed_current','cash-page','general_only',NULL)")
        self.con.execute('UPDATE model_features SET operating_cashflow_to_abs_profit_ytd=NULL')
        self.con.execute("INSERT INTO gaps VALUES(0,'cash_profit','dated_consolidated_profit_missing','unresolved')")
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT new_value FROM factor_changes WHERE factor='cash_profit'").fetchall(),[(1.5,)])
        self.assertEqual(self.con.execute('SELECT new_value FROM flag_changes').fetchall(),[(True,)])
        self.assertEqual(self.con.execute('SELECT net0 FROM month_components').fetchall(),[(10.0,)])
        self.con.execute('UPDATE model_features SET loss_flag=false')
        project_month(self.con)
        self.assertEqual(self.con.execute('SELECT count(*) FROM flag_changes').fetchall(),[(0,)])
        self.assertEqual(self.con.execute('SELECT loss_flag FROM projected_features').fetchall(),[(False,)])

    def test_existing_endpoint_conflict_blocks_only_exact_new_roa(self):
        self.con.execute("INSERT INTO endpoint_blocks VALUES ('A',DATE '2021-03-31','general_only','assets_py','assets',DATE '2020-03-31',50,DATE '2021-05-01',DATE '2021-05-31','2021-05')")
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT count(*) FROM factor_changes WHERE factor='roa_ttm'").fetchall(),[(0,)])
        self.assertEqual(self.con.execute("SELECT reason FROM remaining_reasons WHERE factor='roa_ttm'").fetchall(),[('asset_endpoint_edition_unresolved',)])
        self.assertEqual(self.con.execute("SELECT count(*) FROM factor_changes WHERE factor='ep'").fetchall(),[(1,)])
        self.con.execute('UPDATE endpoint_blocks SET amt=51')
        project_month(self.con)
        self.assertEqual(self.con.execute("SELECT new_value FROM factor_changes WHERE factor='roa_ttm'").fetchall(),[(.36,)])


if __name__=='__main__':unittest.main()
