import unittest

import duckdb

from quant_core.ml_complete_opening_roles import (
    build_opening_policy, explained_opening, explained_opening_guard, opening_comparisons,
)


class OpeningRolesTest(unittest.TestCase):
    def setUp(self):
        self.c=duckdb.connect()
        self.addCleanup(self.c.close)
        self.c.execute("""CREATE TABLE ps(security_id VARCHAR,stock_code VARCHAR,part DATE,pub DATE,version_id VARCHAR,
            if_adjusted INT,copies INT,balance_check VARCHAR,total_assets DECIMAL(32,2),total_liabilities DECIMAL(32,2),
            parent_equity DECIMAL(32,2));
            INSERT INTO ps VALUES ('x','x','2020-12-31','2021-03-08','original',0,1,'pass',101,50,51),
              ('x','x','2020-12-31','2022-03-15','adjusted',1,1,'pass',111,60,51);
            CREATE VIEW clean AS SELECT * FROM ps WHERE copies=1 AND balance_check='pass';
            CREATE TABLE dates AS SELECT 'x' symbol,DATE '2020-12-31' period,DATE '2021-03-08' pub;
            CREATE TABLE bal AS SELECT 'x' Stkcd,DATE '2020-12-31' Accper,'A' Typrep,
                101 A001000000,50 A002000000,51 A003100000,'1' IfCorrect,'2021-03-08' DeclareDate,
                'member' src_member,21 src_start;
            CREATE TABLE candidates AS SELECT 'x' sid,DATE '2020-12-31' part,'assets' term,
                DATE '2022-03-15' pub, DATE '2021-12-31' carrier,101 amt,'general_only' AS template,
                'printed_comparative' route,repeat('1',64)||'@3|元|consolidated|instant|printed|audited_columns'
                ||'|opening_cny=111|opening_col=2|previous_close_col=3' witness""")

    def rows(self):
        opening_comparisons(self.c)
        return self.c.sql('SELECT resolution_witness FROM opening_comparisons').fetchall()

    def test_exact_amount_and_candidate_are_required(self):
        proof,=self.rows()
        self.assertIn('PandaOriginal=original|PandaOpening=adjusted|CSMAR=member@21',proof[0])
        sql="""SELECT """+explained_opening()+""" FROM candidates p CROSS JOIN
            (SELECT security_id sid,part,'assets' term,pub,total_assets amt,copies,
                    balance_check,version_id FROM ps WHERE if_adjusted=1) o"""
        self.assertEqual(self.c.execute(sql).fetchone(),(True,))
        self.c.execute("UPDATE candidates SET route='other'")
        self.assertEqual(self.c.execute(sql).fetchone(),(False,))
        self.c.execute("UPDATE candidates SET route='printed_comparative'")
        self.c.execute("UPDATE ps SET total_assets=110 WHERE if_adjusted=1")
        self.assertFalse(self.rows())

    def test_original_must_be_distinct_unique_clean_and_match_csmar(self):
        for sql in ("UPDATE bal SET A001000000=102","UPDATE bal SET DeclareDate='2023-03-08'",
                    "UPDATE ps SET copies=2 WHERE if_adjusted=1","UPDATE ps SET balance_check='fail' WHERE if_adjusted=1",
                    "UPDATE ps SET pub='2023-03-08' WHERE if_adjusted=0",
                    "UPDATE ps SET if_adjusted=0 WHERE version_id='adjusted'",
                    "UPDATE candidates SET template='bank'",
                    "UPDATE candidates SET witness=replace(witness,'opening_col=2','opening_col=3')",
                    "INSERT INTO ps SELECT * REPLACE ('disputed' AS version_id,70 AS total_assets) FROM ps WHERE if_adjusted=0",
                    "INSERT INTO candidates SELECT * REPLACE (replace(witness,'opening_cny=111','opening_cny=120') AS witness) FROM candidates"):
            with self.subTest(sql=sql):
                self.c.execute('BEGIN')
                self.c.execute(sql)
                self.assertFalse(self.rows())
                self.c.execute('ROLLBACK')

    def add_guard(self):
        self.c.execute("""CREATE TABLE guards AS SELECT 'x' stock_code,'x' security_id,DATE '2022-03-15' AS day,
            '2020q4' report_period,'total_assets' field,'comparative_close_basis_unresolved' field_guard,
            'comparative_close_basis_unresolved' repair_guard,NULL::VARCHAR v1_guard,111 native_value,
            ['adjusted'] supplier_versions,[1] supplier_flags,true balance_ok,true recognized,true supported,
            false bad_date,false same_day_conflict,false AS partial""")

    def test_only_one_previously_unresolved_closing_role_matches(self):
        self.rows()
        self.add_guard()
        sql='SELECT '+explained_opening_guard()+' FROM candidates p CROSS JOIN guards g'
        self.assertEqual(self.c.execute(sql).fetchone(),(True,))
        for change in ("v1_guard='other_guard'","field='total_liabilities'","supplier_versions=['other_id']",
                       "native_value=114","supplier_flags=[0]","partial=true","repair_guard='other_guard'"):
            self.c.execute('BEGIN')
            self.c.execute('UPDATE guards SET '+change)
            self.assertEqual(self.c.execute(sql).fetchone(),(False,))
            self.c.execute('ROLLBACK')

    def test_policy_checks_all_conflicts_on_the_candidate_key(self):
        self.rows()
        self.add_guard()
        self.c.execute("""CREATE TABLE observations9 AS SELECT security_id sid,part,'assets' term,pub,total_assets amt,
            copies,balance_check,version_id FROM ps""")

        def policy():
            build_opening_policy(self.c)
            return self.c.sql('SELECT observation_ok,guard_ok FROM opening_policy').fetchall()
        self.assertEqual(policy(),[(True,True)])
        for change,expected in [
            ("DELETE FROM observations9", (False,True)),
            ("INSERT INTO observations9 SELECT * REPLACE (NULL::DATE AS pub) FROM observations9 LIMIT 1", (False,True)),
            ("INSERT INTO observations9 SELECT * REPLACE ('other' AS version_id) FROM observations9 WHERE copies=1 AND amt=111", (False,True)),
            ("INSERT INTO observations9 SELECT * REPLACE (2 AS copies) FROM observations9 WHERE amt=111", (False,True)),
            ("INSERT INTO observations9 SELECT * REPLACE (101 AS amt,'fail' AS balance_check) FROM observations9 WHERE amt=111", (False,True)),
            ("INSERT INTO observations9 SELECT * REPLACE (NULL::VARCHAR AS version_id) FROM observations9 WHERE amt=111", (False,True)),
            ("INSERT INTO guards SELECT * REPLACE ('other' AS repair_guard) FROM guards", (True,False)),
            ("INSERT INTO guards SELECT * REPLACE (NULL::DATE AS day) FROM guards", (True,False)),
            ("INSERT INTO guards SELECT * REPLACE (['other'] AS supplier_versions) FROM guards", (True,False)),
            ("INSERT INTO guards SELECT * REPLACE ('another' AS security_id) FROM guards", (True,True)),
            ("UPDATE guards SET day=day+1", (True,False)),
        ]:
            with self.subTest(change=change):
                self.c.execute('BEGIN')
                self.c.execute(change)
                self.assertEqual(policy(),[expected])
                self.c.execute('ROLLBACK')
