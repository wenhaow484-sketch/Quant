from datetime import date
from decimal import Decimal
import unittest

import duckdb

from quant_core.annual_recovery_companions import _balanced_total, _reconcile


class Page:
    def __init__(self,lines):
        self.text='\n'.join(lines)

    def get_text(self,**kwargs):
        return self.text


class CompanionTest(unittest.TestCase):
    def totals(self,heading='合并资产负债表（续）',equity='15.00',summary='35.00',term='2022-06-30'):
        doc=[Page(['本报告期末    上年度末','总资产    '+summary+'    30.00    16.67']),
             Page([heading,'2022年6月30日','金额单位均为人民币元','负债和所有者权益  期末余额  上年年末余额',
                   '负债合计    20.00    18.00','所有者权益合计    '+equity+'    12.00',
                   '负债和所有者权益总计    35.00    30.00'])]
        return _balanced_total(doc,date(2022,6,30),{('assets',term):{Decimal(35)}})

    def test_pair_of_statements_and_named_total(self):
        row,=self.totals()
        self.assertEqual((row[1],row[2],row[3],row[6]),('2022-06-30',Decimal(35),2,'signed_summary@1+liabilities_and_equity'))

    def test_period_scope_reconciliation_and_summary(self):
        for kw in (dict(term='2021-06-30'),dict(heading='母公司资产负债表'),dict(equity='15.01'),dict(summary='34.99')):
            with self.subTest(kw=kw):
                self.assertEqual(self.totals(**kw),[])

    def test_in_month_correction_is_only_available_next_signal(self):
        with duckdb.connect() as c:
            c.execute("""CREATE TABLE ledger AS SELECT '000001.SZ' sid,DATE '2022-09-30' report_period,
                DATE '2021-12-31' fy,'general_only' AS template,'assets_py' AS role,'assets' term,DATE '2021-09-30' part,
                10.00 amt,2 AS days,2 AS eligible_days,DATE '2023-03-10' lo,DATE '2023-03-13' hi,
                DATE '2022-10-28' clock,'2023-03' AS month,[DATE '2023-03-10',DATE '2023-03-13'] signal_days,[true,true] valid_days;
                CREATE TABLE native AS SELECT '000001' sid,part,term,11.00 amt,'1' flag,'2023-03-10' declared,
                'FS_Combas' src_member,100 src_start FROM ledger; CREATE TABLE main_clocks AS SELECT '000001' symbol,
                part AS period,DATE '2021-10-28' pub FROM ledger;
                CREATE TABLE editions AS SELECT sid,part,term,DATE '2023-03-10' pub,11.00 amt,true clean,0 adj,'new' version_id FROM ledger;
                CREATE TABLE structured_decisions AS SELECT sid,part,term,pub,amt FROM editions LIMIT 0""")
            _reconcile(c)
            self.assertEqual(c.sql('SELECT lo,comparison,days FROM audit_segments ORDER BY lo').fetchall(),[
                (date(2023,3,10),'no_comparable_dual_edition',1),
                (date(2023,3,13),'baseline_differs_from_prior_dual_source_edition',1)])
