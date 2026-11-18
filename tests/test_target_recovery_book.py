"""Ordinary equity excludes instruments; physical blank rows require full closure."""
import unittest
from decimal import Decimal
import duckdb
from quant_core.target_recovery_book import ordinary_section,instrument_section,daily_patches,instrument_windows
from datetime import date


class BookSectionTests(unittest.TestCase):
    def section(self,*,retained='-150.00',tools='20.00',parent='-30.00',premium=''):
        rows=['所有者权益:','股本 100.00  100.00','资本公积 '+premium,'盈余公积 0.00  0.00',
              '未分配利润 '+retained+'  0.00','其他权益工具 '+tools+'  0.00',
              '其中:永续债 '+tools+'  0.00','归属于母公司所有者权益合计 '+parent+'  100.00']
        return [(1,row) for row in rows]

    def test_signed_ordinary_equity_is_not_parent_equity(self):
        result=ordinary_section(self.section(),('current','comparative'),dict(unit='元',amt='-30.00'))
        self.assertEqual((Decimal(result['ordinary']),Decimal(result['nonordinary'])),(Decimal('-50'),Decimal('20')))
        self.assertIn('资本公积',result['printed_blank_rows'])

    def test_parent_does_not_supply_unproved_instrument_or_missing_component(self):
        section=self.section();section.insert(3,(1,'未解释项目 50.00 0.00'))
        self.assertIsNone(ordinary_section(section,('current','comparative'),dict(unit='元',amt='-30.00')))
        section=self.section();section=[row for row in section if not row[1].startswith('其他权益工具')]
        self.assertIsNone(ordinary_section(section,('current','comparative'),dict(unit='元',amt='-30.00')))

    def test_column_or_unclosed_amount_cannot_be_selected(self):
        self.assertIsNone(ordinary_section(self.section(),('current','opening','comparative'),dict(unit='元',amt='-30')))
        self.assertIsNone(ordinary_section(self.section(),('current','comparative'),dict(unit='元',amt='-31')))

    def test_explicit_parent_minus_tools_does_not_require_all_common_detail(self):
        section=[(1,'所有者权益:'),(1,'资本公积 有待核对的明细'),(1,'其他权益工具 120.00  80.00'),
                 (1,'归属于母公司所有者权益合计 100.00  90.00')]
        result=instrument_section(section,('current','comparative'),dict(unit='元',amt='100'))
        self.assertEqual(result['ordinary'],'-20.00')
        self.assertEqual(result['nonordinary'],'120.00')

    def test_explicit_instruments_reject_contradictory_child_balance(self):
        section=self.section(tools='20.00')
        section[-2]=(1,'其中:永续债 25.00  0.00')
        self.assertIsNone(instrument_section(section,('current','comparative'),dict(unit='元',amt='-30')))


class BookDailyTests(unittest.TestCase):
    def test_dates_parent_matching_and_conflicts_are_security_day_specific(self):
        with duckdb.connect(config={'threads':2,'memory_limit':'128MB'}) as con:
            con.execute('''CREATE TABLE days AS SELECT '2021-05' month_key,0 ord,'A' security_id,'A' stock_code,
              DATE '2021-05-06' trade_date,DATE '2021-03-31' report_period,true price_volume_valid,
              'book' cohort,'general_only' kind,NULL::DOUBLE ordinary_book_cny,DATE '2021-04-30' first_disclosure,
              36 report_age_days,100::DOUBLE vendor_positive_market_cap_cny,-30::DOUBLE parent_equity_end_cny''')
            con.execute('''CREATE TABLE candidates AS SELECT 'A' sid,DATE '2021-03-31' part,DATE '2021-04-30' pub,
              NULL::DATE last_day,-50::DECIMAL(32,2) ordinary,-30::DECIMAL(32,2) parent,20::DECIMAL(32,2) nonordinary,
              'printed_complete_ordinary_equity' route,'page' witness''')
            daily_patches(con)
            self.assertEqual(con.execute('SELECT new_value FROM approved').fetchall(),[(-50.0,)])
            con.execute("UPDATE candidates SET last_day=DATE '2021-05-05'")
            daily_patches(con);self.assertEqual(con.execute('SELECT count(*) FROM approved').fetchall(),[(0,)])
            con.execute('UPDATE candidates SET last_day=NULL')
            con.execute("INSERT INTO candidates SELECT sid,part,pub,last_day,-51,parent,21,route,'other-page' FROM candidates")
            daily_patches(con);self.assertEqual(con.execute('SELECT count(*) FROM approved').fetchall(),[(0,)])


class InstrumentVersionTests(unittest.TestCase):
    def test_explicit_latest_field_is_not_backfilled_before_revision(self):
        windows,status=instrument_windows(20,date(2021,4,1),'1','2021-05-01',[])
        self.assertEqual(windows,[(date(2021,5,1),Decimal(20),None)])
        self.assertEqual(status,'explicit_latest_instrument_edition')

    def test_closed_field_chain_preserves_original_and_revised_balances(self):
        events=[dict(day=date(2021,5,1),before=10,after=20,related=True,ok=True)]
        windows,status=instrument_windows(20,date(2021,4,1),'1','2021-05-01',events)
        self.assertEqual(windows,[(date(2021,4,1),Decimal(10),date(2021,5,1)),(date(2021,5,1),Decimal(20),None)])
        self.assertEqual(status,'closed_instrument_correction_chain')

    def test_missing_instrument_is_not_zero_and_negative_needs_evidence(self):
        self.assertEqual(instrument_windows(None,date(2021,4,1),'0','',[])[0],[])
        self.assertEqual(instrument_windows(-1,date(2021,4,1),'0','',[])[0],[])

    def test_extra_unclosed_declared_revision_never_backfills_old_balance(self):
        events=[dict(day=date(2021,5,1),before=10,after=20,related=True,ok=True)]
        windows,status=instrument_windows(20,date(2021,4,1),'1','2021-05-01,2021-09-01',events)
        self.assertEqual(windows,[(date(2021,9,1),Decimal(20),None)])
        self.assertEqual(status,'explicit_latest_instrument_edition')


if __name__=='__main__':unittest.main()
