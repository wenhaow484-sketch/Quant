from collections import defaultdict
from datetime import date,timedelta
from decimal import Decimal
import unittest
from unittest.mock import Mock,patch

import duckdb

from quant_core.ml_parent_filings import estimate_start,match_pair,printed_parent,reported_split
from quant_core.ml_parent_panel import calculate
from quant_core.ml_parent_versions import Observation,correction_scope,version_intervals


FIRST=date(2022,4,28)
LATER=FIRST+timedelta(days=90)


def obs(n,*,adjusted=False,confirmed=True):
    return Observation(n,'published-id',None,True,adjusted and confirmed,not adjusted)


class VersionTests(unittest.TestCase):
    def test_explicit_source_needs_no_additional_ownership_document(self):
        for value in (Decimal('-3.10'),Decimal('0'),Decimal('7')):
            facts,why,_=version_intervals(FIRST,value,{FIRST:{'fence'}},{})
            self.assertEqual(why,'csmar_reported_parent')
            self.assertEqual((facts[0]['pub'],facts[0]['amt'],facts[0]['panda_version']),(FIRST,value,None))

    def test_missing_or_unpublished_amount_and_undated_revision(self):
        for date_,value in [(None,1),(FIRST,None),(FIRST,float('nan'))]:
            self.assertEqual(version_intervals(date_,value,{},{} )[0],[])
        self.assertEqual(version_intervals(FIRST,1,{None:{'fence'}},{})[0],[])
        self.assertEqual(version_intervals(FIRST,1,{}, {FIRST:[obs(float('nan'))]})[1],'csmar_reported_parent')

    def test_later_conflict_ends_after_its_own_public_day(self):
        facts,_,_=version_intervals(FIRST,10,{}, {FIRST:[obs(10)],LATER:[obs(9,adjusted=True)]})
        self.assertEqual(facts[0]['last_signal_day'],LATER)
        self.assertEqual(facts[0]['pub'],FIRST)

    def test_no_same_day_vote_and_no_resurrection_after_hard_conflict(self):
        rec={FIRST:[obs(10),obs(10)],LATER:[obs(10,adjusted=True)]}
        self.assertFalse(version_intervals(FIRST,10,{},rec)[0])
        self.assertFalse(version_intervals(FIRST,10,{FIRST:{'two_accounting_bases'}},{LATER:[obs(10,adjusted=True)]})[0])

    def test_partial_correction_can_resume_only_from_a_dated_republication(self):
        d=FIRST+timedelta(days=10)
        rec={FIRST:[obs(10)],d:[obs(10,adjusted=True,confirmed=False)],LATER:[obs(10,adjusted=True)]}
        facts,reason,_=version_intervals(FIRST,10,{FIRST:{'partial_correction'}},rec)
        self.assertEqual(reason,'partial_correction')
        self.assertEqual([(f['pub'],f['route']) for f in facts],[(LATER,'panda_dated_parent_republication')])

    def test_correction_in_same_identified_filing_requires_its_own_snapshot(self):
        flags={FIRST:{'periodic:one'}}
        self.assertFalse(version_intervals(FIRST,10,flags,{})[0])
        self.assertFalse(version_intervals(FIRST,10,flags,{FIRST:[obs(10,adjusted=True)]})[0])
        self.assertEqual(version_intervals(FIRST,10,flags,{FIRST:[obs(10)]})[1],'csmar_named_periodic_filing')
        self.assertFalse(version_intervals(FIRST,10,{FIRST:{'periodic:one','periodic:two'}},{FIRST:[obs(10)]})[0])

    def test_later_after_amount_never_becomes_the_initial_version(self):
        d=FIRST+timedelta(days=5)
        facts,_,_=version_intervals(FIRST,30,{LATER:{'later_terminal_after','after_matches'}},{d:[obs(30,adjusted=True)]})
        self.assertEqual([x['pub'] for x in facts],[LATER])

    def test_expiry_and_reopening_do_not_fill_the_intervening_dates(self):
        cut=FIRST+timedelta(days=8)
        f,_,_=version_intervals(FIRST,10,{cut:{'fence'}},{LATER:[obs(10,adjusted=True)]})
        self.assertEqual([(x['pub'],x['last_signal_day']) for x in f],[(FIRST,cut),(LATER,None)])

    def test_document_does_not_establish_an_absent_provider_amount(self):
        self.assertFalse(version_intervals(FIRST,42,{},{},override=True)[0])
        f,_,_=version_intervals(FIRST,42,{}, {FIRST:[obs(42)]},override=True)
        self.assertEqual(f[0]['route'],'panda_parent_scope_resolved')

    def test_correction_name_code_scope_and_non_parent_accounts(self):
        self.assertEqual(correction_scope('B002000101','归属于母公司所有者的净利润','2','A'),'parent')
        self.assertEqual(correction_scope(None,'归母净利润','2','A'),'parent')
        self.assertEqual(correction_scope('B002000101','归属于少数股东的净利润','2','A'),'uncertain')
        self.assertEqual(correction_scope('B002000101','归属于母公司普通股股东的净利润','2','A'),'uncertain')
        self.assertEqual(correction_scope(None,'外币财务报表折算差额','2','A'),'other')
        self.assertEqual(correction_scope(None,'归母净利润','2','B'),'other')
        self.assertEqual(correction_scope(None,None,'2','A'),'uncertain')


class PrintedVersionTests(unittest.TestCase):
    def test_printed_current_and_comparative_are_separate(self):
        label='归属于母公司股东的净利润'
        row=label+'  -1,234.00  2,000.20'
        self.assertEqual(printed_parent([row],label),[Decimal('-1234.00'),Decimal('2000.20')])
        self.assertIsNone(printed_parent([row,row],label))
        self.assertIsNone(printed_parent(['少数股东损益  -1,234.00  2,000.20'],label))
    def test_before_after_order_and_row_identity(self):
        lines=['合并利润表','归属于母公司股东的净利润 100.00 30.00 130.00']
        self.assertEqual(match_pair(lines,Decimal(100),Decimal(130),'归属于母公司','before_after'),2)
        self.assertIsNone(match_pair(lines,Decimal(100),Decimal(130),'归属于母公司','after_before'))
        self.assertIsNone(match_pair(['营业成本 100.00 130.00'],Decimal(100),Decimal(130),'归属于母公司','before_after'))

    def test_consolidated_profit_and_ordinary_profit_are_distinct_from_parent(self):
        p=Mock()
        text=('合并利润表\n2019年度 人民币千元\n附注 2019年 2018年\n净利润/(亏损)  800  (700)\n'
              '归属于母公司普通股股东  500  (400)\n归属于永续票据持有者  100  100\n少数股东损益  200  100')
        p.get_text.return_value=text
        self.assertEqual(reported_split(p,2019)['parent'],'600000')
        p.get_text.return_value=text.replace('200  100','210  100')
        self.assertIsNone(reported_split(p,2019))

    def test_prospective_estimate_effective_day_excludes_simulations(self):
        date_clause='本次会计估计变更自2026年7月1日起执行'
        spec=dict(row_page=1,effective_anchor=date_clause,anchors=['审议通过','未来适用法'])
        actual=date_clause+'。董事会审议通过该变更，采用未来适用法，无需对以前年度进行追溯调整。'
        self.assertEqual(estimate_start([actual],spec),date(2026,7,1))
        self.assertIsNone(estimate_start(['假设'+actual],spec))
        self.assertIsNone(estimate_start([actual.replace('无需对以前年度进行追溯调整','对财务状况无重大影响')],spec))


class SharedFactorTests(unittest.TestCase):
    def run_rows(self,profit,eq,*,kind='general_only',basis_day=None,cap=100):
        with duckdb.connect() as c:
            c.execute("""CREATE TABLE audit AS SELECT 'S' security_id,'S' stock_code,d::DATE trade_date,d::DATE signal_day,
                 d feature_available_at,DATE '2023-09-30' report_period,d::DATE-DATE '2023-09-30' report_age_days,
                 DATE '2023-10-30' first_disclosure,DATE '2024-06-01' h0_tick,DATE '2024-06-01' v3_tick,?::DOUBLE usable_cap,
                 true price_volume_valid,NULL::DOUBLE parent_amount,NULL::DOUBLE eq_end,NULL::DOUBLE eq_prior,true on_time,
                 true read_current,? kind FROM range(DATE '2024-06-05',DATE '2024-06-08',INTERVAL '1 day') days(d)""",[cap,kind])
            c.execute("""CREATE TABLE previous_delta AS SELECT security_id,stock_code,trade_date,NULL::VARCHAR parent_proof,
                 NULL::DOUBLE parent_cny,NULL::DOUBLE eq_end,NULL::DOUBLE eq_prior FROM audit LIMIT 0""")
            c.execute("""CREATE TABLE states AS SELECT 'S' security_id,DATE '2023-09-30' period,DATE '2024-06-01' base_tick,
                 DATE '2024-06-05' tick,'csmar_reported_parent' parent_proof,?::DATE profit_block,NULL::DATE equity_block,
                 ?::DOUBLE new_parent,?::DOUBLE equity,10.0 equity_py,DATE '2024-06-20' hi""",[basis_day,profit,eq])
            c.execute("""CREATE TABLE old AS SELECT security_id,stock_code,trade_date,NULL::DOUBLE parent_earnings_yield_ttm,
                 NULL::DOUBLE parent_roe_ttm FROM audit""")
            calculate(c)
            return c.sql("""SELECT a.trade_date,a.parent_profit_ttm_cny,d.ep,d.roe FROM amounts a LEFT JOIN changes d
                USING(security_id,stock_code,trade_date) ORDER BY a.trade_date""").fetchall()
    def test_amount_is_shared_signed_and_main_age_is_inclusive(self):
        rows=self.run_rows(-3,10)
        self.assertEqual(rows[1],(date(2024,6,6),-3,-0.03,-0.3))
        self.assertEqual(rows[2][1:],(None,None,None))
        self.assertEqual(self.run_rows(0,10)[0][1:],(0,0,0))
    def test_no_group_profit_substitution_and_equity_gate_only_affects_roe(self):
        self.assertEqual(self.run_rows(None,10)[0][1:],(None,None,None))
        self.assertEqual(self.run_rows(-3,-2)[0][1:],(-3,-0.03,None))
        self.assertEqual(self.run_rows(-3,10,cap=0)[0][1:],(-3,None,-0.3))
    def test_disclosed_comparative_and_sector_bounds(self):
        self.assertEqual(self.run_rows(-3,10,basis_day='2024-06-05')[1][1:],(None,None,None))
        self.assertEqual(self.run_rows(-3,10,kind='insurance')[0][1:],(None,None,None))
