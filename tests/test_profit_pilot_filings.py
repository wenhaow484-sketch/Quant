import unittest
from datetime import date
from decimal import Decimal

import duckdb

from quant_core.profit_pilot_filings import _edition_window, apply_interval_guards, LATER_518


class PilotFilingVersionsTest(unittest.TestCase):
    def test_first_disagreement_or_duplicate_ends_the_prior_version(self):
        first=date(2022,4,28)
        day=date(2022,8,31)
        next_day=date(2023,4,28)
        end=date(2023,5,1)
        amt=Decimal('12.34')
        versions=[(first,amt,'original',True),(day,amt,'unchanged',True)]
        self.assertEqual(_edition_window(versions,amt,day,end),(end,['unchanged']))
        changed=versions+[(next_day,Decimal('91.00'),'revised',True)]
        self.assertEqual(_edition_window(changed,amt,day,end),(next_day,['unchanged']))
        duplicates=versions+[(day,amt,'competing',True)]
        self.assertEqual(_edition_window(duplicates,amt,day,end),(None,[]))

    def test_future_unknown_and_unbalanced_packages_never_confirm_a_prior_field(self):
        first=date(2022,4,28)
        day=date(2022,8,31)
        last=date(2023,4,28)
        amt=Decimal('-11.23')
        for rows in ([],[(last,amt,'later',True)],[(None,amt,'undated',True)],
                     [(first,amt,'unbalanced',False)],[(first,amt,None,True)],
                     [(first,Decimal('4.00'),'different',True)]):
            with self.subTest(rows=rows):
                self.assertEqual(_edition_window(rows,amt,day,last),(None,[]))


class LaterFilingGuardTest(unittest.TestCase):
    def setUp(self):
        self.db=duckdb.connect(config={'threads':1})
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE pilot_filing_intervals AS SELECT '000518.SZ' sid,DATE '2021-12-31' part,
            'profit' term,DATE '2022-06-10' pub, DATE '2023-04-27' AS last_day,-123::DECIMAL(32,2) amt,
            'correction_limited_to_receivables_note' route,'doc/page' witness,
            '99ef480b2700f66abbcfa0a3af05ac49fd33dd35150dc42d4eecb2e6e9af7e61' report_sha,61 pdf_page,
            'a95d446deb8b559ec7352c4dcc4f196be0773fa0ec82e40fb10a514820bdcd31' notice_sha,1 notice_page;
            CREATE TABLE pilot_filing_panda(security_id VARCHAR,stock_code VARCHAR,report_end DATE,announced_on DATE,
                version_id VARCHAR,if_adjusted INT,net_profit DECIMAL(32,2),same_day_contents INT,balance_check VARCHAR,
                reported_currency VARCHAR,reported_unit VARCHAR,accounting_standard VARCHAR);
            CREATE TABLE pilot_filing_guards(security_id VARCHAR, stock_code VARCHAR,report_period VARCHAR,field VARCHAR,
                day DATE,field_guard VARCHAR,v1_guard VARCHAR,repair_guard VARCHAR,native_value DECIMAL(32,2),
                supplier_versions VARCHAR[],supplier_flags INTEGER[],balance_ok BOOLEAN,recognized BOOLEAN,supported BOOLEAN,
                bad_date BOOLEAN,same_day_conflict BOOLEAN,partial BOOLEAN,strict_action VARCHAR,strict_status VARCHAR);
            CREATE TABLE pilot_filing_journal(security_id VARCHAR,report_period VARCHAR,field VARCHAR,disclosure_date DATE,
                status VARCHAR,action VARCHAR,value DECIMAL(32,2),evidence_version VARCHAR,source VARCHAR);
            CREATE TABLE pilot_filing_events(security_id VARCHAR,stated_period DATE,CorrectionYear VARCHAR,event_day DATE,
                AccountingSubjectCode VARCHAR,Title VARCHAR);
            CREATE TABLE pilot_directory_revisions(sid VARCHAR,part DATE,day DATE,url VARCHAR);
            CREATE TABLE pilot_filing_scope(security_id VARCHAR,part DATE,review_period DATE,pub DATE,
                document VARCHAR,scope_change BOOLEAN)""")
        day,version,action,status=LATER_518[0]
        self.db.execute("""INSERT INTO pilot_filing_panda VALUES('000518.SZ','000518.SZ','2021-12-31',
            ?,?,1,-123,1,'pass','CNY','元','PRC_CAS')""",[day,version])
        self.db.execute("""INSERT INTO pilot_filing_guards VALUES ('000518.SZ','000518.SZ','2021q4',
            'net_profit',?,'unresolved_correction_notice','unresolved_correction_notice','',-123,[?],[1],
            true,true,true,false,false,false,?,?)""",[day,version,action,status])
        self.db.execute("""INSERT INTO pilot_filing_journal VALUES
            ('000518.SZ','2021q4','net_profit',?,'unverified_version','raw_only',NULL,NULL,NULL)""",[day])

    def test_every_later_guard_and_journal_must_be_explained(self):
        apply_interval_guards(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM pilot_filing_interval_guards WHERE resolved").fetchall()[0][0],2)
        for change in ("UPDATE pilot_filing_guards SET supplier_versions=['other']",
                       "INSERT INTO pilot_filing_panda SELECT * FROM pilot_filing_panda",
                       "UPDATE pilot_filing_panda SET net_profit=-122",
                       "INSERT INTO pilot_filing_journal SELECT * REPLACE ('other' AS action) FROM pilot_filing_journal",
                       "UPDATE pilot_filing_intervals SET notice_sha='other'"):
            with self.subTest(change=change):
                self.db.execute('BEGIN')
                self.db.execute(change)
                apply_interval_guards(self.db)
                self.assertEqual(self.db.execute('SELECT last_day FROM pilot_filing_intervals').fetchall()[0][0],date(2022,8,20))
                self.db.execute('ROLLBACK')

    def test_unknown_correction_or_new_original_stops_the_interval(self):
        for stmt,expected in [
            ("INSERT INTO pilot_filing_events VALUES('000518.SZ',NULL,NULL,NULL,NULL,'Undated correction')",[]),
            ("INSERT INTO pilot_filing_events VALUES('000518.SZ','2021-12-31',NULL,'2022-08-10','B002000000','Net profit')",
             [(date(2022,8,10),)]),
            ("INSERT INTO pilot_directory_revisions VALUES('000518.SZ','2021-12-31','2022-09-15','corrected')",
             [(date(2022,9,15),)]),
            ("INSERT INTO pilot_filing_journal SELECT * REPLACE (NULL AS disclosure_date) FROM pilot_filing_journal",[])]:
            with self.subTest(stmt=stmt):
                self.db.execute('BEGIN')
                self.db.execute(stmt)
                apply_interval_guards(self.db)
                self.assertEqual(self.db.sql('SELECT last_day FROM pilot_filing_intervals').fetchall(),expected)
                self.db.execute('ROLLBACK')
