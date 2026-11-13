from decimal import Decimal
import unittest

import duckdb

from quant_core.ml_complete_financial_revenue import repeat_revenue_boundaries, statement_pair


class FinancialRevenueTests(unittest.TestCase):
    def test_separate_ordinary_and_total_columns(self):
        lines = ['合并利润表','2020 年度','（除特别注明外，金额单位均为人民币元）','项目   附注  本期金额  上期金额',
                 '一、营业总收入   六、注释47    10,000.00  4,000.00','其中：营业收入   六、注释47  0.00    2.25']
        self.assertEqual(statement_pair(lines,2020)['ordinary'],(Decimal('0'),Decimal('2.25')))
        self.assertIsNone(statement_pair([*lines[:-1],lines[-1].replace('营业收入','主营业务收入')],2020))
        self.assertIsNone(statement_pair([*lines[:3],lines[3].replace('本期金额  上期金额','上期金额  本期金额'),*lines[4:]],2020))
        self.assertIsNone(statement_pair(['母公司利润表',*lines[1:]],2020))
        self.assertIsNone(statement_pair([*lines,*lines[-1:]],2020))
        self.assertIsNone(statement_pair(lines,2019))

    def test_only_adjacent_exact_source_and_amount_can_repeat(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE financial_revenue_pairs AS SELECT 'S' sid,DATE '2020-12-31' part,
                DATE '2019-12-31' prior_part, DATE '2021-04-24' pub,2.5 current_amt,1.5 prior_amt;
                CREATE TABLE facts AS SELECT 'S' security_id,DATE '2020-12-31' part,'revenue' term,
                    DATE '2021-04-25' starts,DATE '2021-04-24' pub,2.5 amount,'csmar_clean_statement' route,
                    'src' member,'8' locator,'sha' witness;
                INSERT INTO facts SELECT * REPLACE(starts+1 AS starts) FROM facts;
                INSERT INTO facts SELECT * REPLACE(DATE '2021-04-29' AS starts) FROM facts LIMIT 1;
                INSERT INTO facts SELECT * REPLACE('other' AS security_id) FROM facts;
                INSERT INTO facts SELECT * REPLACE('profit' AS term) FROM facts""").fetchall()
            repeat_revenue_boundaries(con)
            self.assertEqual([('S','revenue','2021-04-26')],con.execute(
                'SELECT security_id,term,starts::VARCHAR FROM repeat_revenue_facts').fetchall())
            con.execute("""INSERT INTO facts SELECT * REPLACE('different-source' AS witness)
                FROM repeat_revenue_facts""").fetchall()
            repeat_revenue_boundaries(con)
            self.assertEqual([],con.execute('SELECT * FROM repeat_revenue_facts').fetchall())
            con.execute("DELETE FROM facts WHERE witness='different-source'").fetchall()
            con.execute("UPDATE facts SET amount=NULL,route='version_expired' WHERE starts=DATE '2021-04-25'").fetchall()
            repeat_revenue_boundaries(con)
            self.assertEqual([],con.execute('SELECT * FROM repeat_revenue_facts').fetchall())


if __name__=='__main__':
    unittest.main()
