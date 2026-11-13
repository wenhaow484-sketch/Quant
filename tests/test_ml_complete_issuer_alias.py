import unittest

import duckdb

from quant_core.identity_alias import ALIAS, OLD, SECURITY_ID
from quant_core.ml_complete_issuer_alias import check_days, stage_printed_aliases


class PrintedIssuerAliasTests(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute(f"""CREATE TABLE alias_candidate_keys(security_id VARCHAR,stock_code VARCHAR,
                trade_date DATE,price_volume_valid BOOLEAN);
            INSERT INTO alias_candidate_keys VALUES ('{SECURITY_ID}','{OLD}','2025-02-14',true),
                ('{SECURITY_ID}','{ALIAS}','2025-02-17',true),('{SECURITY_ID}','{ALIAS}','2025-02-18',true);
            CREATE TABLE alias_resolved_month AS SELECT '2025-02' period,'monthly-sha' sha;
            CREATE TABLE alias_day_evidence AS SELECT '{OLD}' code,DATE '2025-02-14' AS day,
                'verified_direct_cap_alias' decision,'monthly-sha' identity_sha""")

    def printed(self):
        self.con.execute(f"""CREATE TABLE proofs AS SELECT '{OLD}' sid,DATE '2024-12-31' part,'ordinary_book' term,
                DATE '2025-02-15' pub,3::DECIMAL(32,2) amt,part carrier,'general_only' AS template,
                NULL::VARCHAR entity,'printed_current' route,'pdfsha@3|元|consolidated|instant|source' witness,
                '2026-01-01' received,NULL::DATE last_day;
            CREATE TABLE print9 AS SELECT p.*, 'doc' doc_id FROM proofs p;
            CREATE TABLE alias_filing_traces AS SELECT 'doc' id,'{OLD}' sid,DATE '2025-02-15' pub,'pdfsha' sha,
                'located_fields' status,NULL::VARCHAR AS error,'source-report-url' url;
            CREATE TABLE notices(Symbol VARCHAR,yr INTEGER,pub DATE);
            CREATE TABLE new_revisions(sid VARCHAR,part DATE,pub DATE);
            INSERT INTO new_revisions VALUES ('{ALIAS}','2024-12-31','2025-02-18');
            CREATE TABLE bounds(sid VARCHAR,part DATE,term VARCHAR,pub DATE);
            CREATE TABLE candidates AS SELECT * EXCLUDE(last_day),last_day AS cutoff FROM proofs LIMIT 0;
            CREATE TABLE target AS SELECT sid,part,term,DATE '2025-02-14' lo,DATE '2025-02-28' hi FROM proofs""")

    def test_nontrading_publication_keeps_then_active_code_and_new_code_revision_closes_interval(self):
        check_days(self.con)
        self.printed()
        self.assertTrue(stage_printed_aliases(self.con))
        sid,cutoff,witness = self.con.execute('SELECT sid,cutoff::VARCHAR,witness FROM candidates').fetchone()
        self.assertEqual((sid,cutoff),(SECURITY_ID,'2025-02-18'))
        self.assertIn('pdfsha@3|元|consolidated|instant|source',witness)
        self.assertIn('issuer_code='+OLD,witness)
        self.assertIn('issuer_pdf=source-report-url',witness)
        self.assertEqual(2,self.con.execute('SELECT count(*) FROM target').fetchone()[0])

    def test_inactive_code_and_competing_amount_cannot_nominate_a_value(self):
        check_days(self.con)
        self.printed()
        self.con.execute(f"INSERT INTO print9 SELECT * REPLACE('{ALIAS}' AS sid,4 AS amt) FROM print9")
        self.assertFalse(stage_printed_aliases(self.con))
        self.con.execute("DROP TABLE alias_printed_candidates")
        self.con.execute(f"UPDATE proofs SET sid='{ALIAS}'")
        self.con.execute(f"UPDATE print9 SET sid='{ALIAS}',amt=3")
        self.con.execute(f"UPDATE target SET sid='{ALIAS}'")
        self.con.execute(f"UPDATE alias_filing_traces SET sid='{ALIAS}'")
        self.assertFalse(stage_printed_aliases(self.con))

    def test_mismatched_or_duplicate_candidate_day_is_rejected(self):
        self.con.execute(f"INSERT INTO alias_candidate_keys VALUES ('other','{ALIAS}','2025-02-17',true)")
        with self.assertRaisesRegex(ValueError,'issuer-day'):
            check_days(self.con)

    def test_pretransition_days_require_exact_resolution_witness(self):
        self.con.execute("UPDATE alias_resolved_month SET sha='other'")
        with self.assertRaisesRegex(ValueError,'issuer-day'):
            check_days(self.con)


if __name__ == '__main__':
    unittest.main()
