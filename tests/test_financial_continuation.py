"""合成三表、披露和更正见证。测试只写入临时库。"""

from __future__ import annotations

import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_core import financial_continuation as fc
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.infra.database import memory_database
from quant_core.infra.locking import LockHeldError, exclusive_file_lock
from quant_core.infra.publication import PublicationReader

DAY = "2026-11-04"


def fixture(db, reader, pins, through):
    db.execute("""
        CREATE TABLE valuation AS
        SELECT x AS trade_date, '000001.SZ' AS security_id, '000001.SZ' AS stock_code, 'ledger' AS finance_sha256,
            DATE '2026-09-30' AS report_period, DATE '2026-10-27' AS disclosure_date,
            DATE '2026-10-27' AS report_version_date, NULL::DATE AS ep_annual_csmar_date,
            true AS known_identity, true AS receipt_matches, false AS retry_pending, true AS ep_matches,
            true AS bp_matches, true AS report_clock_ok, .014 AS parent_earnings_yield_ttm,
            false AS receipts_before_0915, TIMESTAMPTZ '2026-11-28 21:00:00+08' AS finance_checked_at
        FROM (VALUES (DATE '2026-11-02'),(DATE '2026-11-03'),(DATE '2026-11-04')) d(x);
        CREATE TABLE closing_days AS
            SELECT trade_date,stock_code,14 AS parent_profit_ttm_cny,.014 AS ep,true AS finance_checked
            FROM valuation;
        CREATE TABLE old_features AS
            SELECT DATE '2026-10-30' AS trade_date,'000001.SZ' AS security_id,'000001.SZ' AS stock_code,
            .2::DOUBLE AS parent_roe_ttm,.3::DOUBLE AS revenue_yoy,.5::DOUBLE AS liabilities_to_assets,
            -0.666667 AS operating_cashflow_to_abs_profit_ytd,8.0/220 AS consolidated_roa_ttm;
        CREATE TABLE old_calendar AS SELECT trade_date,stock_code,security_id,DATE '2026-09-30' AS report_period,
            DATE '2026-10-27' AS first_disclosure,'general_only' AS kind FROM old_features;
        CREATE TABLE filings AS
            SELECT 'ledger' AS ledger,'000001.SZ' AS symbol,0 AS if_adjusted,false AS unverified_profit,
            false AS unverified_equity,quarter,date,par AS is_n_income_attr_p,eq AS bs_total_hldr_eqy_exc_min_int,
            'raw' AS batch_id FROM (VALUES ('2026q3','20261027',4,80),('2025q3','20251028',30,60),
            ('2025q4','20260425',40,65)) f(quarter,date,par,eq);
        CREATE TABLE dates AS SELECT 'ledger' AS ledger,'000001.SZ' AS symbol, 'raw' AS batch_id, *
            FROM (VALUES ('20250930','20251028'), ('20251231','20260425')) d(end_date,actual_disclosure_date);
        CREATE TABLE prior_reports AS
            SELECT '000001.SZ' AS stock_code,'000001.SZ' AS security_id, 0 AS if_adjusted,'pass' AS balance_check,*
            FROM (VALUES ('2025q3',DATE '2025-09-30',DATE '2025-10-28',60,30,100,50,100),
                ('2025q4',DATE '2025-12-31',DATE '2026-04-25',65,40,110,60,110))
                t(report_period,report_end,announced_on,parent_equity,parent_profit,total_assets,net_profit,revenue);
        CREATE TABLE main_reports AS
            SELECT '000001.SZ' AS stock_code,'000001.SZ' AS security_id,0 AS if_adjusted,
                  'pass' AS balance_check,'2026q3' AS report_period,DATE '2026-09-30' AS report_end,
                  DATE '2026-10-27' AS announced_on,80 AS parent_equity,4 AS parent_profit,120 AS total_assets,
                  -6 AS net_profit,130 AS revenue,60 AS total_liabilities,60 AS total_equity,
                  -4 AS operating_cashflow,1 AS version_id,1 AS raw_ordinal,'raw' AS raw_batch_id,
                  TIMESTAMPTZ '2026-11-06 08:30:00+08' AS retrieved_at;
        CREATE TABLE IAR_Rept AS SELECT '000001' AS Stkcd, *
            FROM (VALUES ('2025-09-30','2025-10-28'),('2025-12-31','2026-04-25'),
                         ('2026-09-30','2026-10-27')) t(Accper,Annodt);
        CREATE TABLE IAR_Forecdt AS SELECT Stkcd,Accper,Annodt AS Actudt FROM IAR_Rept;
        CREATE TABLE FS_Combas AS SELECT '000001' AS Stkcd,'0' AS IfCorrect,'A' AS Typrep,*
            FROM (VALUES ('2025-09-30',60,100,50,50),('2025-12-31',65,110,55,55),('2026-09-30',80,120,60,60))
                  t(Accper,A003100000,A001000000,A002000000,A003000000);
        CREATE TABLE FS_Comins AS SELECT '000001' AS Stkcd,'0' AS IfCorrect,'A' AS Typrep,*
            FROM (VALUES ('2025-09-30',100,50,30),('2025-12-31',110,60,40),('2026-09-30',130,-6,4))
                  t(Accper,B001101000,B002000000,B002000101);
        CREATE TABLE FS_Comscfd AS SELECT '000001' AS Stkcd,'0' AS IfCorrect,'A' AS Typrep,
            '2026-09-30' AS Accper,-4 AS C001000000;
        CREATE TABLE AEC_FinErrCrrct AS SELECT '000099' AS Symbol,'2026-09-30' AS CorrectionAccouPeri,
            '2026' AS CorrectionYear,'2026-10-31' AS DeclareDate;
        CREATE TABLE AEC_FinResAnn AS SELECT '000099' AS Symbol,NULL::VARCHAR AS Accper,
            '2026-11-03' AS DeclareDate,'2' AS CorrectionType
    """)
    return dict(rows=3)


def evaluate(mutation=""):
    with memory_database() as db:
        fixture(db, None, None, DAY)
        if mutation:
            db.execute(mutation)
        fc.join_evidence(db)
        limits = fc.calculate(db)
        counts, reasons = fc.summary(db, 3, DAY, limits)
        rows = db.execute("SELECT * FROM review ORDER BY trade_date").df()
    return rows, counts, reasons


class ContinuationTests(unittest.TestCase):
    def test_formulas_and_isolation(self):
        rows, counts, _ = evaluate()
        self.assertEqual(counts["joint_candidate"], 3)
        self.assertEqual(counts["unknown_detail_rows"], 3)
        self.assertEqual(counts["joint_usable"], 0)
        for name, value in zip(fc.NAMES.values(), (0.2, 0.3, 0.5, -4 / 6, 8 / 220), strict=True):
            self.assertAlmostEqual(rows.iloc[0]["candidate_" + name], value)
            self.assertEqual(counts["factors"][name]["anchor_mismatch"], 0)

    def test_notice_next_day_and_nonfinancial(self):
        rows, counts, _ = evaluate("UPDATE AEC_FinResAnn SET Symbol='000001'")
        self.assertEqual(counts["joint_candidate"], 2)
        self.assertEqual(rows.nonfinancial_notice.tolist(), [False, False, True])
        self.assertEqual(rows.reason_parent_roe_ttm.tolist()[-1], "main_notice_hold")

    def test_annual_missing_needs_consistent_witness(self):
        _, counts, _ = evaluate("""
            DELETE FROM dates WHERE end_date='20251231';
            UPDATE valuation SET ep_annual_csmar_date='2026-04-25'
        """)
        self.assertEqual(counts["joint_annual_supplement"], 3)
        _, counts, _ = evaluate(
            "UPDATE dates SET actual_disclosure_date='20260426' WHERE end_date='20251231'"
        )
        self.assertEqual(counts["joint_candidate"], 0)
        self.assertEqual(counts["factors"]["revenue_yoy"]["candidate"], 3)

    def test_period_conflict_and_alias(self):
        _, counts, _ = evaluate("INSERT INTO filings SELECT * FROM filings WHERE quarter='2025q3'")
        self.assertEqual(counts["joint_candidate"], 0)
        self.assertEqual(counts["factors"]["liabilities_to_assets"]["candidate"], 3)
        _, counts, _ = evaluate("UPDATE valuation SET known_identity=false")
        self.assertTrue(all(not item["candidate"] for item in counts["factors"].values()))

    def test_valuation_amount_and_clock_must_match(self):
        _, counts, _ = evaluate("UPDATE closing_days SET parent_profit_ttm_cny=13")
        self.assertEqual(counts["factors"]["parent_roe_ttm"]["candidate"], 0)
        self.assertEqual(counts["factors"]["consolidated_roa_ttm"]["candidate"], 3)
        _, counts, _ = evaluate("UPDATE IAR_Forecdt SET Actudt='2026-10-28' WHERE Accper='2026-09-30'")
        self.assertTrue(all(not item["candidate"] for item in counts["factors"].values()))

    def test_ambiguous_keys_are_not_deduplicated(self):
        with self.assertRaisesRegex(ValueError, "denominator_or_key"):
            evaluate("INSERT INTO FS_Combas SELECT * FROM FS_Combas WHERE Accper='2026-09-30'")

    def test_new_correction_window_requires_revalidation(self):
        with self.assertRaisesRegex(ValueError, "correction_window"):
            evaluate("UPDATE AEC_FinErrCrrct SET DeclareDate='2026-11-01'")

    def test_amount_conflict_and_comparator(self):
        _, counts, why = evaluate("UPDATE old_features SET liabilities_to_assets=.501")
        self.assertEqual(counts["factors"]["liabilities_to_assets"]["anchor_mismatch"], 3)
        self.assertEqual(why["liabilities_to_assets"], {"anchor_difference_exceeds_tolerance": 3})
        _, counts, _ = evaluate("UPDATE FS_Comscfd SET C001000000=0")
        self.assertEqual(counts["factors"]["operating_cashflow_to_abs_profit_ytd"]["candidate"], 0)
        self.assertEqual(counts["factors"]["consolidated_roa_ttm"]["candidate"], 3)

    def test_incomplete_and_later_versions(self):
        for change in (
            "DELETE FROM main_reports",
            "UPDATE valuation SET report_version_date=trade_date",
            "UPDATE filings SET unverified_equity=true WHERE quarter='2026q3'",
        ):
            _, counts, _ = evaluate(change)
            self.assertEqual(counts["joint_candidate"], 0)
            self.assertEqual(counts["rows"], 3)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"QUANT_DATA_ROOT": temp.name}))
        self.settings = load_settings()
        self.enterContext(patch.object(fc, "bind_sources", side_effect=fixture))
        self.pins = self.enterContext(patch.object(fc, "current_inputs", return_value={"version": 1}))

    def test_audit_does_not_create_directory(self):
        self.assertIsNone(fc.status(self.settings))
        audit = fc.audit(self.settings, through=DAY)
        self.assertEqual(audit["summary"]["joint_candidate"], 3)
        self.assertFalse(fc._root(self.settings).exists())

    def test_only_explicit_publish(self):
        for args in (["publish"], ["publish", "--wri"]):
            run = subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "scripts/financial_continuation.py"), *args],
                capture_output=True,
                check=False,
            )
            self.assertEqual(run.returncode, 2)
            self.assertIn(b"--write", run.stderr)
        self.assertFalse(fc._root(self.settings).exists())

    def test_publication_reuse_retention_and_readback(self):
        first = fc.publish(self.settings, through=DAY)
        self.assertEqual(first, fc.publish(self.settings, through=DAY))
        self.pins.return_value = {"version": 2}
        second = fc.publish(self.settings, through=DAY)
        reader = PublicationReader(self.settings)
        record = reader.json(second["manifest"])
        self.assertEqual(record["previous"], first["manifest"])
        self.assertEqual(fc.status(self.settings, manifest=first["manifest"]), first)
        with memory_database() as db:
            path = reader.file(record["availability"])
            counts = db.execute(
                "SELECT count(*),count(revenue_yoy),count(parent_roe_ttm) FROM read_parquet(?)", [str(path)]
            ).fetchall()
            self.assertEqual(counts, [(3, 0, 0)])
        reader.file(record["candidates"]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            fc.status(self.settings)

    def test_mutation_rollback_and_lock(self):
        result = fc.publish(self.settings, through=DAY)
        with self.assertRaises(ValueError):
            fc.publish(self.settings, through="2026-11-03")
        with exclusive_file_lock(fc._root(self.settings) / "publish.lock"), self.assertRaises(LockHeldError):
            fc.publish(self.settings, through=DAY)
        self.pins.side_effect = [{"version": 2}, {"version": 3}]
        with self.assertRaisesRegex(ValueError, "inputs_changed"):
            fc.publish(self.settings, through=DAY)
        self.assertEqual(fc.status(self.settings), result)

    def test_incomplete_write_does_not_advance_pointer(self):
        result = fc.publish(self.settings, through=DAY)
        self.pins.return_value = {"version": 2}
        with (
            patch.object(fc, "_verified_copy", side_effect=ValueError("incomplete")),
            self.assertRaises(ValueError),
        ):
            fc.publish(self.settings, through=DAY)
        self.assertEqual(fc.status(self.settings), result)
