import unittest

import duckdb

from quant_core.ml_finance_panel import FEATURE_NAMES
from quant_core.target_recovery_panel import FIELDS, month_counts, project_month
from quant_core.target_recovery_queue import select_targets


class TargetRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)

    def test_scope_requires_exact_combo_and_matches_noneligible_company_period(self):
        self.con.execute("""CREATE TABLE remaining(month_key VARCHAR,ord BIGINT,security_id VARCHAR,
            stock_code VARCHAR,trade_date DATE,report_period DATE,price_volume_valid BOOLEAN,factor VARCHAR,reason VARCHAR)""")
        for ordinal, eligible, items in [
            (0,True,[('bp','ordinary_equity_scope_or_version')]),
            (1,False,[('bp','ordinary_equity_scope_or_version')]),
            (2,True,[('bp','dated_parent_equity_missing')]),
            (3,True,[('revenue_yoy','prior_revenue_missing'),('bp','ordinary_equity_scope_or_version')]),
            (4,False,[('revenue_yoy','current_revenue_missing')])]:
            for factor, reason in items:
                self.con.execute("INSERT INTO remaining VALUES ('2024-05',?,'X','X',DATE '2024-05-01'+?::INT,"
                                 "DATE '2024-03-31',?,?,?)",[ordinal,ordinal,eligible,factor,reason])
        select_targets(self.con)
        self.assertEqual(self.con.sql('SELECT ord,cohort FROM targets ORDER BY ord').fetchall(),[(0,'book'),(1,'book')])

    def test_signed_ordinary_equity_and_independent_missing_profit_endpoints(self):
        common = ("SELECT i AS ord,'X' AS security_id,'X' AS stock_code, DATE '2024-05-01'+i::INT AS trade_date,"
                  "DATE '2024-03-31' AS report_period,true AS price_volume_valid")
        money = []
        for field in FIELDS:
            value = {'parent_equity_end_cny':'100','assets_end_cny':'200','assets_prior_end_cny':'200',
                     'revenue_ytd_cny':'101'}.get(field,'NULL')
            money.append(value+'::DOUBLE AS '+field)
        self.con.execute('CREATE TABLE annual_money AS '+common+','+','.join(money)+
                         ',100::DOUBLE AS vendor_positive_market_cap_cny FROM range(2) x(i)')
        formula = {'bp':"CASE WHEN i=1 THEN 0.5 END",
                   **{k:"CASE WHEN i=0 THEN 0.5 END" for k in ('ep','parent_roe_ttm','revenue_yoy','roa_ttm')}}
        self.con.execute('CREATE TABLE annual_features AS '+common+','+','.join(
            formula.get(k,'1')+'::DOUBLE AS '+v for k,v in FEATURE_NAMES.items())+' FROM range(2) x(i)')
        self.con.execute("""CREATE TABLE target_days AS SELECT *, '2024-05' AS month_key,
            CASE ord WHEN 0 THEN 'book' ELSE 'profit_revenue' END AS cohort,CASE ord WHEN 0 THEN 'bp'
            ELSE 'ep,parent_roe_ttm,revenue_yoy,roa_ttm' END AS missing FROM annual_money""")
        self.con.execute("""CREATE TABLE all_proofs AS SELECT month_key,ord,security_id,stock_code,trade_date,
             report_period,p.field,p.new_value,DATE '2024-04-30' AS pub,NULL::DATE AS last_day,
             'verified' AS route,'statement#3' AS witness FROM target_days JOIN (VALUES
               (0,'ordinary_book_cny',-60),(1,'parent_profit_ttm_cny',-5),
               (1,'consolidated_profit_ttm_cny',-10),(1,'prior_revenue_ytd_cny',0)) p(i,field,new_value) ON p.i=ord""")
        project_month(self.con,'2024-05')
        self.assertEqual(self.con.sql('SELECT ord,factor,new_value FROM factor_changes ORDER BY 1,2').fetchall(),
                         [(0,'bp',-0.6),(1,'ep',-0.05),(1,'roa_ttm',-0.05)])
        counts = month_counts(self.con,'2024-05')
        self.assertEqual(next(row['added'] for row in counts if row['pool']=='price_volume' and row['factor']=='all_eight'),1)
