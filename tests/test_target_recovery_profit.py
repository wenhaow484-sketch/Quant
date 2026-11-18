from datetime import date
from decimal import Decimal
import unittest

from quant_core.target_recovery_profit import _table_pairs


def report(title='合并年初到报告期末利润表',unit='元',right='上期发生额'):
    return {1:[(30,20,185,title),(325,38,380,'单位:'+unit),
        (30,56,64,'项目'),(208,56,268,'本期发生额'),(345,56,405,right),
        (30,97,120,'五、净利润'),(211,97,265,'(50.25)'),(351,97,402,'35.59'),
        (30,130,145,'1.归属于母公司股东的净利润'),(208,130,265,'-60.15'),(347,130,402,'30.01'),
        (30,166,135,'其中:营业收入'),(201,166,265,'6,000.00'),(341,166,402,'5,000.00')]}


class ProfitIncomeColumns(unittest.TestCase):
    end=date(2024,9,30)

    def test_cumulative_signed_current_and_comparative(self):
        values=_table_pairs(report(),self.end)
        for term,wanted in [('profit',('-50.25','35.59')),('parent_profit',('-60.15','30.01')),
                            ('revenue',('6000','5000'))]:
            row,=values[term]
            self.assertEqual(dict(row[0]),dict(zip(('current','comparative'),map(Decimal,wanted))))

    def test_reject_quarter_parent_adjustment_and_units(self):
        for sample in [report(title='合并利润表'),report(title='母公司年初到报告期末利润表'),
                       report(right='上期调整前发生额'),report(unit='千元')]:
            self.assertFalse(_table_pairs(sample,self.end))

    def test_reversed_years_and_next_page_scope(self):
        data=report(title='合并利润表')
        data[1][3]=(208,56,268,'2023年前三季度')
        data[1][4]=(345,56,405,'2024年前三季度')
        data[2]=[(30,55,150,'母公司利润表'),
                 (30,85,120,'五、净利润'),(211,85,265,'850.00'),(351,85,402,'755.00')]
        row,=_table_pairs(data,self.end)['profit']
        self.assertEqual(dict(row[0])['comparative'],Decimal('-50.25'))

    def test_no_two_values_from_separate_rows(self):
        data=report();data[1][7]=(351,114,402,'35.59')
        self.assertNotIn('profit',_table_pairs(data,self.end))

    def test_split_page_four_quarter_columns_only_uses_cumulative_pair(self):
        data={1:[(150,680,230,'合并利润表'),(190,696,255,'2024年1—9月'),(220,712,300,'单位:元')],
              2:[(30,55,60,'项目'),(140,55,200,'2024年第三季'),(235,55,295,'2023年第三季'),
                 (330,55,390,'2024年前三季'),(425,55,485,'2023年前三季'),
                 (140,68,200,'度(7-9月)'),(235,68,295,'度(7-9月)'),
                 (330,68,390,'度(1-9月)'),(425,68,485,'度(1-9月)'),
                 (30,100,110,'五、净利润'),(147,100,191,'1.00'),(242,100,286,'2.00'),
                 (337,100,381,'30.00'),(432,100,476,'40.00')]}
        row,=_table_pairs(data,self.end)['profit']
        self.assertEqual(dict(row[0]),{'current':Decimal('30.00'),'comparative':Decimal('40.00')})
        data[2][8]=(425,68,485,'度(7-9月)')
        self.assertFalse(_table_pairs(data,self.end))
