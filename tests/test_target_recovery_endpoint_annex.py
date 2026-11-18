import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from quant_core.target_recovery_endpoint_annex import _annual_pages, _followup, _statement_page


class LeaseAnnexTests(unittest.TestCase):
    quarter = date(2021,3,31)
    amount = {'assets': Decimal('12345678.00'), 'parent_equity': Decimal('5432100.00')}

    def test_reviewed_quarter_dates_named_balances_and_confirmed_adoption(self):
        page = ('合并资产负债表(经审阅)主要数据单位:万元项目2021年3月31日2020年12月31日'
                '资产总计1,234.57归属于母公司所有者权益总计543.21'
                '公司于2021年开始执行新租赁准则,新确认租赁负债所致')
        self.assertEqual(_statement_page([page],self.quarter,self.amount),1)
        for replacement in [('2021年3月31日','2020年12月31日'),('归属于母公司所有者权益总计','所有者权益总计'),
                            ('开始执行','计划执行'),('1,234.57','1,234.56')]:
            self.assertIsNone(_statement_page([page.replace(*replacement)],self.quarter,self.amount))

    def test_transition_scoped_to_opening_consolidated_balance(self):
        text=('首次执行新租赁准则调整首次执行当年年初财务报表相关情况'
              '合并资产负债表单位:元币种:人民币项目2020年12月31日2021年1月1日调整数'
              '资产总计200.00220.0020.00负债合计80.00100.0020.00'
              '归属于母公司所有者权益120.00120.00'
              '2021年1月1日的合并资产负债表中租赁负债在中报披露为121元,本期将其中20元重分类至一年内到期的非流动负债中'
              '2021年起首次执行新租赁准则追溯调整前期比较数据的说明□适用√不适用')
        amounts={'资产总计':(200,220,20),'负债合计':(80,100,20)}
        self.assertEqual(_annual_pages([text],self.quarter,amounts),1)
        for before,after in [('合并资产负债表单位','母公司资产负债表单位'),('120.00120.00','120.00119.99'),
                             ('□适用√不适用','√适用□不适用'),('80.00100.00','80.00101.00')]:
            self.assertIsNone(_annual_pages([text.replace(before,after)],self.quarter,amounts))

    def test_later_notice_requires_both_full_scope_and_all_signed_pairs(self):
        rec={'sid':'000001.SZ','pub':'2022-06-11','url':'https://example.invalid/1.PDF','document':{'sha256':'abc'}}
        part=date(2021,3,31)
        notice=('证券代码:000001本次会计差错更正仅影响2020年度、2021年度的应收账款、合同资产、应收票据、应收款项融资、'
                '信用减值损失及资产减值损失,对资产总额、负债总额、所有者权益总额及利润总额、净利润和归属于上市公司股东净利润不产生影响')
        pages=[notice,'','']
        rows=[]
        for scope in 'ABCD':
            for table,pair in [('1',('A001111000','A001128000')),('2',('B001212000','B001307000'))]+(
                    [('1',('A001110000','A001127000'))] if scope in 'AB' else []):
                for code,delta in zip(pair,(-10,10)):
                    before=100+len(rows)
                    after=before+delta
                    rows.append(('1',table,scope,code,before,delta,after,'exact','matched_id',date(2021,12,31),'member',len(rows)))
                    pages[1 if scope in 'AC' else 2]+=f'{before:.2f}{delta:.2f}{after:.2f} '
        con=Mock()
        con.execute.return_value.fetchall.return_value=rows
        def outcome(text):
            with patch('quant_core.target_recovery_endpoint_annex._pages',return_value=text):
                return _followup(con,None,rec,date(2022,3,31),part,date(2022,4,30))
        self.assertTrue(outcome(pages))
        self.assertIsNone(outcome([notice.replace('不产生影响','不产生重大影响'),*pages[1:]]))
        self.assertIsNone(outcome([notice,pages[1],'']))
        con.execute.return_value.fetchall.return_value=rows[:-1]
        self.assertIsNone(outcome(pages))
