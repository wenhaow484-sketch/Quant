from datetime import date,timedelta
import unittest

import duckdb
import pandas as pd

from quant_core.style_coverage_filings import annual_allocation,bank_allocation,ordinary_profit
from quant_core.style_coverage_market import event_window,share_hash
from quant_core.style_coverage_panel import values
from quant_core.style_coverage_results import summarize
from quant_core.style_coverage_states import ROLES


class FilingEvidenceTests(unittest.TestCase):
    def test_current_money_header_and_wrapped_label(self):
        head='本报告期利润分配及资本公积金转增股本预案 单位：元 币种：人民币 现金分红金额（含税） 80 '
        tail=' 现金分红金额占合并报表中归属于上市公司普通股股东的净利润的比率（%） 1'
        self.assertEqual(ordinary_profit(head+'合并报表中归属于上市公司普通股 -1,234.50 股东的净利润'+tail),'-1234.50')
        self.assertEqual(ordinary_profit(head+'分红年度合并报表中归属于上市公司普通股股东的净利润 0'+tail),'0')
        self.assertIsNone(ordinary_profit(head.replace('单位：元','单位：万元')+'分红年度合并报表中归属于上市公司普通股股东的净利润 123'+tail))
        self.assertIsNone(ordinary_profit(head+'分红年度合并报表中归属于上市公司普通股股东的净利润 23 24'+tail))
        self.assertIsNone(ordinary_profit('基本每股收益 单位：元 '+tail))

    def test_bank_requires_two_monetary_deductions_and_cumulative_period(self):
        note='在计算当期每股收益时，归属于本行股东的净利润扣除了已发放的优先股股息1亿元和永续债利息2亿元。'
        table='支付的优先股股利（元）100,000,000 支付的永续债利息（元）200,000,000 1-9月累计'
        self.assertEqual(bank_allocation([note,table],'2024q3')[:2],(2,'300000000'))
        self.assertIsNone(bank_allocation([note,table],'2024q1'))
        self.assertIsNone(bank_allocation([note,table.replace('200,000,000','0')],'2024q3'))
        self.assertIsNone(bank_allocation(['',table],'2024q3'))

    def test_bank_annual_bridge(self):
        t='人民币百万元 金额单位均为人民币百万元 2023年度 2022年度\n归属于母公司股东的本年净利润 40 30\n减：母公司优先股宣告股息 (3) (2)\n母公司永续债利息 (7) (6)\n归属于母公司普通股股东的净利润 30 22'
        self.assertEqual(annual_allocation(t,2023)[0],'10000000')
        self.assertIsNone(annual_allocation(t.replace('30 22','31 22'),2023))

    def test_event_does_not_restart_after_a_capital_conflict(self):
        d=date(2023,3,1)
        sample=[(d+timedelta(days=i),a,a) for i,a in enumerate((90,100,100,100,110,100))]
        case=dict(public_day='2023-03-02',basis='2023-03-02',kind='cancel',before=share_hash(90),after=share_hash(100))
        rows,prior=event_window(sample,case)
        self.assertTrue(prior)
        self.assertEqual([a[0] for a in rows],[d+timedelta(days=2),d+timedelta(days=3)])
        mixed=[(day,n,200) for day,n,_ in sample]
        self.assertFalse(event_window(mixed,case)[0])
        self.assertEqual(event_window(mixed,dict(case,kind='A_only_rights'))[0],rows)


def fixture_panel(con,*,profit=-2,cfo=-3,book=-8,age=250,disclose='2024-01-02',baseline_cash=None,
               ordinary=-10,scope='general_only',old_market=100,src_reason='qualified_direct_close',
               event=None,quarter=None,period='2023-12-31',parts=None):
    num=lambda x: 'NULL::DOUBLE' if x is None else str(float(x))+'::DOUBLE'
    keys="'S'::VARCHAR security_id,'S'::VARCHAR stock_code,DATE '2024-04-01' trade_date"
    con.execute(f"""CREATE TABLE g AS SELECT {keys},0::BIGINT file_row_number,true price_volume_valid,
        DATE '{period}' report_period,DATE '2024-03-01' state_day,DATE '{disclose}' first_disclosure,{age} report_age_days,
        '{scope}' kind,'verified' publication_status, {num(old_market)} market_a,{num(old_market)} market_common,
        NULL::DOUBLE size,NULL::DOUBLE bp,NULL::DOUBLE book_value,{num(book)} signed_common,
        'nonpositive_ordinary_equity' book_reason,100.0 direct_cap,1.0 plain_close,true fresh,
        100.0 total_a_shares,100.0 total_shares,0 preferred_shares,false preferred_flag,false stated_preferred,
        DATE '2023-12-31' basis_day,'{src_reason}' direct_reason,50::DOUBLE parent_equity""")
    old=','.join('NULL::DOUBLE AS '+n for n in ('size','bp','profit_common','roa_ttm','revenue_yoy','leverage','parent_roe_ttm',
            'assets','liabilities','revenue_ytd','prior_revenue','parent_profit_ttm','previous_parent_equity'))
    reasons=','.join("'component_unavailable' AS "+n+'_reason' for n in ('roa_ttm','revenue_yoy','leverage','parent_roe_ttm','cash_profit'))
    dates=','.join('NULL::DATE AS '+n+'_public_day' for n in ('parent','cash_profit','roa_ttm','revenue_yoy','leverage'))
    con.execute(f"""CREATE TABLE f AS SELECT {keys},0::BIGINT file_row_number,{old},{reasons},{dates},NULL::VARCHAR parent_detail,
        {num(baseline_cash)} cash_profit,{num(profit)} consolidated_profit_ytd,{num(cfo)} ocf_ytd""")
    typed={'ordinary':ordinary,'net':profit,'cash':cfo,'parent':-6,'equity':50,'equity_py':10,
           'asset':100,'asset_py':80,'debt':150,'income':12,'income_py':0}
    typed.update(parts or {})
    slots=[]
    for k in ROLES:
        slots.extend([f'{num(typed.get(k))} AS {k}',f'{num(typed.get(k))} AS raw_{k}',f'true AS proof_{k}'])
    con.execute(f"CREATE TABLE states AS SELECT 'S' security_id, DATE '{period}' period, DATE '2024-03-01' state_day,"
                "DATE '2024-03-01' tick,"+','.join(slots))
    con.execute("CREATE TABLE quarter_checks(symbol VARCHAR,period DATE,disclosed DATE,public_day DATE,last_day DATE,"
                "implied_shares DOUBLE,version_id VARCHAR,fi_member VARCHAR)")
    con.execute('CREATE TABLE events(code VARCHAR,kind VARCHAR,sha256 VARCHAR,shares_a DOUBLE,valid_from DATE,valid_through DATE)')
    con.execute('CREATE TABLE books(symbol VARCHAR,period DATE,displayed_ordinary DOUBLE,ordinary_proof VARCHAR,disclosed DATE,parent DOUBLE,a_clean BOOLEAN)')
    con.execute('CREATE TABLE sector_books(symbol VARCHAR,kind VARCHAR,period DATE,ordinary DOUBLE,disclosed DATE,member VARCHAR,row_offset BIGINT)')
    if event:
        con.execute("UPDATE g SET total_shares=140,direct_cap=140")
        con.execute("INSERT INTO events VALUES ('S',?,'public',100,'2024-03-20','2024-04-10')",[event])
    if quarter:
        con.execute("INSERT INTO quarter_checks VALUES ('S','2023-12-31','2024-01-02','2024-01-02',?,100,'v','member')",[quarter])
    values(con)
    return con.execute('SELECT * FROM result').df().iloc[0]


class CharacteristicTests(unittest.TestCase):
    def test_separate_A_share_scope_and_daily_issuer_cap(self):
        with duckdb.connect() as con:
            r=fixture_panel(con,old_market=None,src_reason='special_or_unclear_share_scope',event='A_only_rights')
            self.assertEqual(r.verified_a,100)
            self.assertTrue(pd.isna(r.verified_common) and pd.isna(r.ep) and pd.isna(r.bp))

    def test_quarter_version_end_stops_all_three_market_uses(self):
        for last,ok in [('2024-04-01',True),('2024-03-31',False)]:
            with self.subTest(last=last),duckdb.connect() as con:
                r=fixture_panel(con,old_market=None,src_reason='independent_anchor_unresolved',quarter=last)
                self.assertEqual(pd.notna(r['size']),ok)
                self.assertEqual(pd.notna(r.bp),ok)
                self.assertEqual(pd.notna(r.ep),ok)

    def test_cumulative_TTM_requires_all_ordinary_components(self):
        for prior,expect in [(4,0.06),(None,None)]:
            with self.subTest(prior=prior),duckdb.connect() as con:
                r=fixture_panel(con,period='2023-09-30',ordinary=-5,parts={'ordinary_fy':15,'ordinary_py':prior})
                if expect is None:
                    self.assertTrue(pd.isna(r.ep))
                else:
                    self.assertEqual(r.ep,expect)

    def test_four_cash_directions_and_old_precision(self):
        for net,ocf,old in ((-2,3,None),(-2,-3,None),(2,-3,-1.4999999),(2,3,1.4999999),(0,3,None),(None,3,None),(0.000001,-3,None),(-2,0,None)):
            with self.subTest(net=net,ocf=ocf),duckdb.connect() as con:
                r=fixture_panel(con,profit=net,cfo=ocf,baseline_cash=old)
                if net not in (None,0):
                    self.assertEqual(r.cash_profit,old if old is not None else ocf/abs(net))
                else:
                    self.assertTrue(pd.isna(r.cash_profit))
                self.assertTrue(pd.isna(r.loss_flag) if net is None else r.loss_flag==(net<0))

    def test_same_scope_signed_values_and_missing_prior_base(self):
        with duckdb.connect() as con:
            r=fixture_panel(con)
            self.assertEqual((r.bp,r.ep,r.parent_roe_ttm,r.leverage),(-0.08,-0.1,-0.2,1.5))
            self.assertLess(r.roa_ttm,0)
            self.assertTrue(pd.isna(r.revenue_yoy))
            self.assertEqual(r.revenue_change_cny,12)
        with duckdb.connect() as con:
            r=fixture_panel(con,book=0,ordinary=0)
            self.assertEqual((r.bp,r.ep),(0,0))
        with duckdb.connect() as con:
            r=fixture_panel(con,book=None,ordinary=None)
            self.assertTrue(pd.isna(r.bp) and pd.isna(r.ep))

    def test_251_or_announcement_day_blocks_new_financial_value(self):
        for params in (dict(age=251),dict(disclose='2024-04-01')):
            with self.subTest(params=params),duckdb.connect() as con:
                r=fixture_panel(con,**params)
                self.assertTrue(pd.isna(r.ep) and pd.isna(r.parent_roe_ttm))
        with duckdb.connect() as con:
            r=fixture_panel(con,old_market=None,src_reason='same_day_cap_share_disagreement')
            self.assertTrue(pd.isna(r['size']) and pd.isna(r.bp) and pd.isna(r.ep))

    def test_zero_pool_and_gross_entry_accounting(self):
        base=dict(month='a',pool='all',factor='bp',raw=102,formula=102,before=99,definition=100,after=101,
                  definition_added=1,evidence_added=1,exited=0,denominator=102)
        empty={k:(0 if isinstance(v,int) else v) for k,v in base.items()}
        frame=pd.DataFrame([base,dict(empty,month='b')])
        result=summarize(frame,['month']).set_index('month')
        self.assertEqual((result.loc['a','added'],result.loc['a','after_days100']),(2,1))
        self.assertTrue(pd.isna(result.loc['b','after_rate']))
