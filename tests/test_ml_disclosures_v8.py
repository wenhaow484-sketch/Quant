"""Synthetic admission and projection regressions for the four jointly checked amounts."""
from datetime import date,datetime,timezone
import unittest

import duckdb

from quant_core.ml_disclosure_directory import page_record
from quant_core.ml_disclosure_queue import ROLES8
from quant_core.ml_disclosure_panel import use_fields


class DisclosureTests(unittest.TestCase):
    def test_directory_filters_and_times(self):
        day=int(datetime(2021,4,20,16,tzinfo=timezone.utc).timestamp()*1000)
        row=dict(announcementTime=day,secCode='000001',announcementTitle='甲股份有限公司首次公开发行股票招股说明书',
                 adjunctUrl='finalpage/2021-04-21/123456.PDF',announcementId='123456')
        self.assertEqual(page_record(row)['pub'],'2021-04-21')
        self.assertEqual(page_record(row)['symbol'],'000001.SZ')
        self.assertIsNone(page_record(dict(row,adjunctUrl='finalpage/2021-04-20/123456.PDF')))
        self.assertIsNone(page_record(dict(row,announcementTitle=row['announcementTitle']+'摘要')))
        self.assertIsNone(page_record(dict(row,announcementTitle=row['announcementTitle']+'（更新后）')))

    def setUp(self):
        self.c=c=duckdb.connect()
        self.addCleanup(c.close)
        c.execute("""CREATE TABLE scored AS SELECT i ord,'X' security_id,'X' stock_code,DATE '2022-01-01'+i::INT trade_date,
            DATE '2022-01-01'+i::INT signal_day,DATE '2021-09-30' report_period,DATE '2021-10-30' first_disclosure,
            DATE '2021-10-31' h0_tick,true general,true read_current,false parent_block,false equity_block,
            90.0::DOUBLE parent0,60.0::DOUBLE parent4,NULL::DOUBLE parent_fy,
            120.0::DOUBLE net0,80.0::DOUBLE net4,NULL::DOUBLE net_fy,110.0::DOUBLE equity,
            NULL::DOUBLE equity_py,200.0::DOUBLE assets,NULL::DOUBLE assets_py,
            20.0::DOUBLE liabilities,100.0::DOUBLE cap,0.0::DOUBLE ocf,NULL::DOUBLE cash_net,
            NULL::DOUBLE parent_final,NULL::DOUBLE net_final,NULL::DOUBLE parent_roe_ttm,
            NULL::DOUBLE roa_ttm,NULL::DOUBLE ep,NULL::DOUBLE cash_profit,NULL::DOUBLE leverage FROM range(4) t(i)""")
        c.execute("""CREATE TABLE pieces(security_id VARCHAR,period DATE,tick DATE,role VARCHAR,part DATE,
                          compatible BOOL,amount DOUBLE,route VARCHAR,starts DATE)""")
        c.execute("""CREATE TABLE pr8(security_id VARCHAR,part DATE,term VARCHAR,pub DATE,last_signal_day DATE,
                                amt DOUBLE,route VARCHAR,witness VARCHAR,version_id VARCHAR)""")
        c.execute('CREATE TABLE scope_guards(security_id VARCHAR,period DATE,pub DATE,wide BOOL)')
        for role,part,amt in [('parent_fy','2020-12-31',-50.),('net_fy','2020-12-31',-80.),
                              ('assets_py','2020-09-30',300.),('equity_py','2020-09-30',90.)]:
            c.execute("INSERT INTO pieces VALUES ('X','2021-09-30','2021-10-31',?,?,true,NULL,NULL,NULL)",[role,part])
            c.execute("INSERT INTO pr8 VALUES ('X',?,?,'2022-01-01','2022-01-03',?,'test','doc#1','v1')",
                      [part,ROLES8[role][0],amt])

    def test_periods_signs_and_inclusive_expiry(self):
        use_fields(self.c)
        observed=self.c.sql("SELECT ep,parent_roe_ttm,roa_ttm FROM v8 ORDER BY ord").fetchall()
        self.assertEqual(observed[0],(None,None,None))
        self.assertEqual(observed[1],(-.2,-.2,-.16))
        self.assertEqual(observed[2],observed[1])
        self.assertEqual(observed[3],observed[0])

    def test_incompatible_period_and_nonpositive_equity(self):
        self.c.execute("UPDATE pieces SET compatible=false WHERE role='net_fy'")
        self.c.execute("UPDATE pr8 SET amt=-10 WHERE term='parent_equity'")
        use_fields(self.c)
        self.assertEqual(self.c.sql("SELECT ep,parent_roe_ttm,roa_ttm FROM v8 WHERE ord=1").fetchall()[0],(-.2,None,None))

    def test_scope_change_after_announcement_preserves_other_terms(self):
        self.c.execute("INSERT INTO scope_guards VALUES ('X','2021-09-30','2022-01-02',false)")
        use_fields(self.c)
        self.assertEqual(self.c.sql("SELECT ep,parent_roe_ttm,roa_ttm FROM v8 WHERE ord=2").fetchall()[0],(None,None,-.16))

    def test_existing_value_and_real_zero_profit(self):
        self.c.execute("UPDATE pr8 SET amt=-30 WHERE term='parent_profit'")
        self.c.execute("UPDATE scored SET ep=0.12 WHERE ord=1")
        use_fields(self.c)
        self.assertEqual(self.c.sql("SELECT ep,parent_final,parent_roe_ttm FROM v8 WHERE ord=1").fetchall()[0],(.12,0.,0.))

    def test_reject_two_active_component_versions(self):
        self.c.execute("INSERT INTO pr8 SELECT * FROM pr8 WHERE term='profit'")
        with self.assertRaisesRegex(ValueError,'Overlapping'):
            use_fields(self.c)
