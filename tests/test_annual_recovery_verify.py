"""Independent replay of candidate keys, zeros, timestamps and duplicate evidence."""
import unittest

import duckdb

from quant_core.annual_recovery_verify import coverage_counts, evidence_checks
from quant_core.ml_finance_panel import FEATURE_NAMES


class AnnualReleaseChecks(unittest.TestCase):
    def setUp(self):
        self.con=duckdb.connect()
        self.addCleanup(self.con.close)

    def test_joint_is_counted_once_with_several_repairs(self):
        con=self.con
        base=','.join(f"{'NULL::DOUBLE' if k in ('ep','roa_ttm') else '0::DOUBLE'} AS {v}"
                      for k,v in FEATURE_NAMES.items())
        con.execute(f"""CREATE TABLE pilot_features AS SELECT 0 ord,'TEST' security_id,'TEST' stock_code,
                      DATE '2022-10-11' trade_date,true price_volume_valid,{base}""")
        con.execute("""CREATE TABLE annual_features AS SELECT * REPLACE(-.05 AS parent_earnings_yield_ttm,
                     0 AS consolidated_roa_ttm) FROM pilot_features""")
        rows,ids=coverage_counts(con)
        self.assertEqual(ids,{'TEST'})
        self.assertEqual({r['factor']:r['added'] for r in rows if r['pool']=='price_volume' and r['added']},
                         {'ep':1,'roa_ttm':1,'all_eight':1})

    def seed(self):
        c=self.con
        key="""0 AS ord,'TEST' AS security_id,'TEST' AS stock_code,DATE '2022-10-11' AS trade_date,
            DATE '2022-09-30' AS report_period"""
        c.execute(f"CREATE TABLE before_money AS SELECT {key},DATE '2022-10-10' first_disclosure")
        c.execute("""CREATE TABLE scope AS SELECT 'TEST' AS sid,DATE '2022-09-30' carrier""")
        c.execute(f"""CREATE TABLE patch AS SELECT {key},DATE '2022-10-10' pub,DATE '2023-01-01' last_day,
            'page' witness,'ep' factor, -5.0 numerator,100.0 denominator, -.05 new_value""")
        c.execute(f"""CREATE TABLE amount_patch AS SELECT {key},DATE '2022-10-10' pub,DATE '2023-01-01' last_day,
            'page' witness,'parent_profit_ttm_cny' field,-5.0 new_value,DATE '2021-12-31' part,
            1.0 current_amount,-4.0 fy_amount,2.0 prior_amount""")
        fields=['-5.0 parent_profit_ttm_cny','100.0 vendor_positive_market_cap_cny','NULL::DOUBLE consolidated_profit_ttm_cny']
        fields.extend('1.0 AS '+k for k in ('assets_end_cny','assets_prior_end_cny','parent_equity_end_cny',
            'parent_equity_prior_end_cny','revenue_ytd_cny','prior_revenue_ytd_cny','liabilities_end_cny','ordinary_book_cny',
            'operating_cashflow_ytd_cny','consolidated_profit_ytd_cny'))
        c.execute(f"CREATE TABLE annual_money AS SELECT {key},"+','.join(fields))

    def test_negative_profit_and_wrong_denominator(self):
        self.seed()
        evidence_checks(self.con)
        self.con.execute('UPDATE patch SET denominator=50,new_value=-.1')
        with self.assertRaisesRegex(ValueError,'Factor'):
            evidence_checks(self.con)

    def test_publication_day_is_not_usable(self):
        self.seed()
        self.con.execute('UPDATE amount_patch SET pub=trade_date')
        with self.assertRaisesRegex(ValueError,'Clock'):
            evidence_checks(self.con)

    def test_wrong_prior_year(self):
        self.seed()
        self.con.execute("UPDATE amount_patch SET part=DATE '2020-12-31'")
        with self.assertRaisesRegex(ValueError,'TTM'):
            evidence_checks(self.con)
