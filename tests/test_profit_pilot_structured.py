from decimal import Decimal
import unittest

import duckdb

from quant_core.profit_pilot_structured import reconfirm


class DatedAnnualProfitTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("""CREATE TEMP TABLE structured_needs AS SELECT '600000.SH' sid,DATE '2021-12-31' part,
               DATE '2022-09-30' carrier,'parent_profit' term,DATE '2023-01-30' hi;
            CREATE TEMP TABLE structured_dates(symbol VARCHAR,period DATE,pub DATE,member VARCHAR);
            INSERT INTO structured_dates VALUES ('600000','2021-12-31','2022-04-25','date-original'),
              ('600000','2022-09-30','2022-10-20','date-later');
            CREATE TEMP TABLE structured_proofs AS SELECT sid,part,term,DATE '2022-04-25' pub,part carrier,
                'general_only' AS template,'printed_current' route,'pdf@6|元|consolidated|ytd|current' witness,
                -10::DECIMAL(32,2) amt FROM structured_needs;
            CREATE TEMP TABLE structured_filings AS SELECT '600000.SH' sid,DATE '2022-04-25' pub,'pdf' sha,
                'located_fields' status,NULL::VARCHAR AS error,'report-url' url;
            CREATE TEMP TABLE structured_native AS SELECT '600000' symbol,DATE '2021-12-31' part,
                -10 AS parent,-14 net,'FS' src_member,3 src_start UNION ALL
                SELECT '600000',DATE '2022-09-30',5,7,'FS',30;
            CREATE TEMP TABLE structured_versions(sid VARCHAR,part DATE,pub DATE,adj INTEGER,
                version_id VARCHAR,received VARCHAR,parent DOUBLE,net DOUBLE,copies INTEGER,clean BOOLEAN);
            INSERT INTO structured_versions VALUES ('600000.SH','2021-12-31','2022-04-25',0,'year-original','later',-10,-14,1,true),
                ('600000.SH','2021-12-31','2022-10-20',1,'year-check','later',-10,-14,1,true),
                ('600000.SH','2022-09-30','2022-10-20',0,'quarter','later',5,7,1,true);
            CREATE TEMP TABLE structured_decisions(sid VARCHAR,part DATE,term VARCHAR,pub DATE,decision VARCHAR,amt DOUBLE);
            CREATE TEMP TABLE structured_events(security_id VARCHAR,stated_period DATE,CorrectionYear VARCHAR,event_day DATE,AccountingSubjectCode VARCHAR);
            CREATE TEMP TABLE structured_sector_periods(Stkcd VARCHAR,period DATE)""").fetchall()

    def test_dated_negative_profit_remains_fiscal_not_quarterly(self):
        reconfirm(self.con)
        row=self.con.execute('SELECT part::VARCHAR,carrier::VARCHAR,pub::VARCHAR,amt,witness FROM structured_candidates').fetchall()
        self.assertEqual(row[0][:4],('2021-12-31','2022-09-30','2022-10-20',Decimal('-10')))
        self.assertIn('pdf@6',row[0][-1])
        self.assertIn('year-check',row[0][-1])
        self.assertIn('quarter',row[0][-1])
        self.assertEqual(len(row),1)

    def test_rejects_unrelated_editions_or_factual_version_changes(self):
        for operation in [
            "UPDATE structured_versions SET net=9 WHERE version_id='quarter'",
            "DELETE FROM structured_versions WHERE version_id='year-original'",
            "UPDATE structured_versions SET copies=2 WHERE version_id='year-check'",
            "UPDATE structured_versions SET adj=0 WHERE version_id='year-check'",
            "UPDATE structured_native SET parent=NULL WHERE part=DATE '2021-12-31'",
            "INSERT INTO structured_versions VALUES ('600000.SH','2021-12-31','2022-08-15',1,'changed','later',-10,-12,1,true)",
            "UPDATE structured_filings SET sha='other'",
            "UPDATE structured_proofs SET witness='pdf@6|元|parent|ytd|current'",
            "INSERT INTO structured_sector_periods VALUES ('600000','2022-09-30')",
            "INSERT INTO structured_decisions VALUES ('600000.SH','2021-12-31','parent_profit','2022-09-01','same_day_disagreement',-10)",
            "INSERT INTO structured_events VALUES ('600000.SH','2021-12-31','2021','2022-08-01','B002000101')",
            "INSERT INTO structured_events VALUES ('600000.SH',NULL,'2021',NULL,NULL)",
        ]:
            with self.subTest(operation=operation):
                self.con.execute('BEGIN TRANSACTION')
                self.con.execute(operation)
                reconfirm(self.con)
                self.assertEqual([],self.con.execute('FROM structured_candidates').fetchall())
                self.con.execute('ROLLBACK')


if __name__=='__main__':
    unittest.main()
