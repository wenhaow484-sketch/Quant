from datetime import date
from decimal import Decimal
import unittest

import duckdb

from quant_core.target_recovery_revenue import _notice_scope, _offer_table, target_fields


class TargetRevenueTest(unittest.TestCase):
    def test_reclassification_cannot_release_other_effects(self):
        cover='证券代码:000001关于会计政策变更的公告'
        flow='保证类质量保证费用从“销售费用”项目调整至“营业成本”项目列报。'
        self.assertEqual(_notice_scope([cover,flow],'000001.SZ'),(True,'expense_or_cash_flow_presentation_only',2))
        for text in ('递延所得税资产调整','同时执行新收入准则','新租赁准则确认使用权资产'):
            self.assertFalse(_notice_scope([cover,flow,text],'000001.SZ')[0])
        self.assertFalse(_notice_scope([cover,'对财务状况不会产生重大影响。'],'000001.SZ')[0])
        self.assertFalse(_notice_scope([cover,flow],'000002.SZ')[0])

    def test_offering_names_the_actual_quarter_and_scale(self):
        rows=['（一）合并资产负债表主要数据','单位：万元','项目    2022年6月30日    2021年12月31日',
              '资产总计    51.50    40.00','归属于母公司股东权益合计    28.00    22.00']
        desired={('2022-06-30','assets'),('2021-06-30','assets'),('2022-06-30','parent_equity')}
        self.assertEqual(_offer_table(rows,desired),[
            (date(2022,6,30),'assets',Decimal('515000'),date(2022,6,30),'万元'),
            (date(2022,6,30),'parent_equity',Decimal('280000'),date(2022,6,30),'万元')])
        self.assertFalse(_offer_table(['母公司资产负债表',*rows[1:]],desired))

    def test_staggered_year_month_labels_must_enforce_exact_dates(self):
        rows=['1、合并资产负债表','单位：元','            2021年                2020年',
              '项目','            06月30日              12月31日','资产总计     12,350.11    9,100.02']
        self.assertEqual(_offer_table(rows,{('2021-06-30','assets')})[0][2],Decimal('12350.11'))
        self.assertFalse(_offer_table(rows,{('2020-06-30','assets')}))

    def test_revenue_requires_ordinary_scope_and_cumulative_label(self):
        lines=['合并利润表','单位：元','项目    2022年1-6月    2021年1-6月','营业总收入    85.25    66.00',
               '营业收入    82.25    60.00','母公司利润表','营业收入    42.25    30.00']
        self.assertEqual(_offer_table(lines,{('2021-06-30','revenue')}),
                         [(date(2021,6,30),'revenue',Decimal(60),date(2022,6,30),'元')])

    def test_target_roles_exclude_book_and_revenue_only_balance_endpoints(self):
        with duckdb.connect() as c:
            c.execute("""CREATE TABLE days AS SELECT '2022-07' month_key,1 ord,'001.SZ' security_id,'001.SZ' stock_code,
            DATE '2022-07-05' trade_date,DATE '2022-06-30' report_period,DATE '2022-07-04' first_disclosure,
            DATE '2022-07-04' source_state_day,'general_only' AS kind,'revenue' AS cohort,true price_volume_valid,5 report_age_days,
            11.00 revenue_ytd_cny,NULL::DOUBLE prior_revenue_ytd_cny,NULL::DOUBLE parent_equity_end_cny,
            NULL::DOUBLE parent_equity_prior_end_cny,NULL::DOUBLE assets_end_cny,NULL::DOUBLE assets_prior_end_cny;
            INSERT INTO days SELECT * REPLACE('book' AS cohort,2 AS ord) FROM days""")
            target_fields(c)
            self.assertEqual(c.sql('SELECT role,part FROM rows_needed').fetchall(),[('income_py',date(2021,6,30))])
