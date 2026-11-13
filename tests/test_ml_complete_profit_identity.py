import unittest
import duckdb

from quant_core.ml_complete_profit_identity import check_definitions, propose_amounts


class ProfitIdentityTests(unittest.TestCase):
    def setUp(self):
        self.c = duckdb.connect()
        self.addCleanup(self.c.close)
        self.c.execute("""CREATE TABLE target AS SELECT '600100.SH' sid,DATE '2020-03-31' part,t.term,
            DATE '2020-04-30' hi FROM (VALUES ('profit'),('parent_profit')) t(term);
            CREATE TABLE dates AS SELECT '600100' symbol,DATE '2020-03-31' period,DATE '2020-04-23' pub,'date-witness' member;
            CREATE TABLE clean AS SELECT '600100.SH' security_id, '600100.SH' stock_code, DATE '2020-03-31' part,
            DATE '2020-04-23' pub,0 if_adjusted,1 copies,'pass' balance_check,'CNY' reported_currency,'元' reported_unit,
            'PRC_CAS' accounting_standard,1 same_day_contents,'balance_instant_income_and_cashflow_ytd_candidates' statement_package,
            -2.4::DECIMAL(32,2) net_profit,0::DECIMAL(32,2) parent_profit,'edition' version_id,'retrieval' retrieved_at;
            CREATE TABLE ins AS SELECT '600100' Stkcd, DATE '2020-03-31' Accper, 'A' Typrep,
            '-2.40' B002000000,'0.00' B002000101,'-2.40' B002000201,'income-source' src_member,6 src_start;
            CREATE TABLE ownership_sector_periods(Stkcd VARCHAR,period DATE);
            CREATE TABLE candidates(sid VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(32,2),carrier DATE,
                template VARCHAR,entity VARCHAR,route VARCHAR,witness VARCHAR,received VARCHAR,cutoff DATE)""").fetchall()

    def test_zero_and_loss_from_named_ownership_components_and_repeat(self):
        propose_amounts(self.c)
        self.assertEqual([('parent_profit',0),('profit',-2.4)],[(t,float(v)) for t,v in
                         self.c.execute('SELECT term,amt FROM candidates ORDER BY term').fetchall()])
        self.assertTrue(all('B002000201=-2.40' in v[0] for v in self.c.execute('SELECT witness FROM candidates').fetchall()))
        propose_amounts(self.c)
        self.assertEqual(2,self.c.execute('SELECT count(*) FROM candidates').fetchall()[0][0])

    def test_rejects_missing_ownership_mismatch_scope_or_wrong_edition(self):
        for stmt in ["UPDATE ins SET B002000201=NULL","UPDATE ins SET B002000101='-1'",
                     "UPDATE ins SET Typrep='B'","UPDATE clean SET parent_profit=1",
                     "UPDATE clean SET copies=2","UPDATE clean SET reported_currency='USD'",
                     "UPDATE clean SET if_adjusted=1","UPDATE clean SET same_day_contents=2",
                     "INSERT INTO dates SELECT * REPLACE(pub-1 AS pub) FROM dates",
                     "INSERT INTO ownership_sector_periods SELECT Stkcd,Accper FROM ins"]:
            with self.subTest(stmt=stmt):
                self.c.execute('BEGIN TRANSACTION')
                self.c.execute(stmt)
                propose_amounts(self.c)
                self.assertEqual(0,self.c.execute('SELECT count(*) FROM candidates').fetchall()[0][0])
                self.c.execute('ROLLBACK')

    def test_other_period_financial_template_does_not_change_this_one(self):
        self.c.execute("INSERT INTO ownership_sector_periods SELECT Stkcd,Accper+1 FROM ins")
        propose_amounts(self.c)
        self.assertEqual(2,self.c.execute('SELECT count(*) FROM candidates').fetchall()[0][0])

    def test_unit_and_parent_scope_are_verified_from_des(self):
        defs = {f'csmar.FS_Comins.{code}':dict(name=name,unit='元',source_definitions={'field':'description'})
                for code,name in [('B002000000','净利润'),('B002000101','归属于母公司所有者的净利润'),('B002000201','少数股东损益')]}
        check_definitions(defs)
        defs['csmar.FS_Comins.B002000101']['unit']='千元'
        with self.assertRaises(ValueError):
            check_definitions(defs)


if __name__=='__main__':
    unittest.main()
