import unittest

import duckdb

from quant_core.annual_recovery_cash import decide_cash


class DatedCashDenominator(unittest.TestCase):
    def setUp(self):
        self.c=duckdb.connect()
        self.addCleanup(self.c.close)
        self.c.execute("""
            CREATE TABLE cash_targets AS SELECT '000000.SZ' sid,DATE '2022-09-30' report_period,DATE '2023-04-28' last_signal;
            CREATE TABLE cash_events AS SELECT '000000.SZ' security_id,DATE '2022-09-30' stated_period,
                DATE '2023-04-20' event_day,DATE '2022-10-25' original_notice_day,-10 AS before_yuan,-8 AS after_yuan,
                2 AS adjustment_yuan,'A' state_role,'consolidated' statement_scope,'2' ReportObject,
                'B002000000' AccountingSubjectCode,'五、净利润' AccountingSubject,'2' SubjectType,'1' CorrectionDescription,
                'exact' amount_status,'matched_id' link_status,'notice' AnnouncementID,'locator' ann_locator,
                'xyz' src_member,3 src_start,2022 CorrectionYear;
            CREATE TABLE cash_original AS SELECT '000000.SZ' sid, DATE '2022-09-30' part, 'profit' term,
                DATE '2022-10-25' pub,DATE '2023-04-20' last_day,-10 AS amt, DATE '2022-09-30' carrier,
                'general_only' AS template,'original_and_dated_correction' route,'xyz@3|v1|v2' witness;
            CREATE TABLE cash_versions AS SELECT '000000.SZ' sid,DATE '2022-09-30' part,pub,amt,id version_id,
                '2026-10-01' retrieved_at,true clean,1 copies,0 adj FROM
                (VALUES (DATE '2022-10-25',-10,'v1'),(DATE '2023-04-20',-8,'v2')) t(pub,amt,id);
            CREATE TABLE cash_native AS SELECT '000000' Stkcd,DATE '2022-09-30' Accper,-8 B002000000,
                '2023-04-20' DeclareDate,'native' src_member,43 src_start;
            CREATE TABLE cash_decisions(sid VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(32,2),decision VARCHAR);
            CREATE TABLE cash_facts(security_id VARCHAR,part DATE,term VARCHAR,starts DATE,route VARCHAR,amount DECIMAL(32,2));
            CREATE TABLE cash_guards(security_id VARCHAR,report_period VARCHAR,field VARCHAR,day DATE,field_guard VARCHAR);
            CREATE TABLE cash_scope(security_id VARCHAR,scope_change BOOLEAN,part DATE,review_period DATE,pub DATE);
            CREATE TABLE cash_journal(security_id VARCHAR,report_period VARCHAR,field VARCHAR,disclosure_date DATE,status VARCHAR,value DOUBLE);
            CREATE TABLE cash_notices(sid VARCHAR,yr INTEGER,pub DATE);
        """)

    def test_signed_correction_closes_at_later_edition(self):
        self.c.execute("INSERT INTO cash_versions VALUES('000000.SZ','2022-09-30','2023-04-23',-12,'v3','2026-10-01',true,1,0)")
        decide_cash(self.c)
        self.assertEqual(self.c.execute('SELECT amt,role,last_day::VARCHAR FROM annual_cash_evidence').fetchone(),
                         (-8,'cash_net','2023-04-23'))

    def test_no_backfill_from_future_or_unknown_correction(self):
        self.c.execute("UPDATE cash_versions SET pub='2023-10-20' WHERE version_id='v2'")
        decide_cash(self.c)
        self.assertEqual(self.c.execute('SELECT count(*) FROM annual_cash_evidence').fetchone(),(0,))
        self.c.execute("UPDATE cash_versions SET pub='2023-04-20' WHERE version_id='v2'; "
                       "INSERT INTO cash_events SELECT * REPLACE(NULL AS event_day,NULL AS AccountingSubjectCode) FROM cash_events")
        decide_cash(self.c)
        self.assertEqual(self.c.execute('SELECT count(*) FROM annual_cash_evidence').fetchone(),(0,))
