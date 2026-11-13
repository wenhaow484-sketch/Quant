import unittest
from decimal import Decimal

from quant_core.ml_complete_alias_originals import read_current


class AliasOriginalTests(unittest.TestCase):
    def test_current_amount_under_annual_heading_before_parent_statement(self):
        head = ['3、合并利润表','单位：元','项目 2019年度 2018年度']
        pages = {68:head,69:['1.归属于母公司所有者的净利润   -11.60   9.25','4、母公司利润表',
                              '1.归属于母公司所有者的净利润   888.00   999.00']}
        self.assertEqual(read_current(pages,'parent_profit',68,69,'项目2019年度2018年度'),Decimal('-11.60'))
        self.assertIsNone(read_current(pages,'parent_profit',68,69,'项目2018年度2019年度'))
        pages[68]=[head[0],'单位：万元',head[2]]
        self.assertIsNone(read_current(pages,'parent_profit',68,69,'项目2019年度2018年度'))

    def test_opening_or_other_statement_and_duplicate_amount_rejected(self):
        head = ['1、合并资产负债表','单位：元','项目 2020年3月31日 2019年12月31日']
        cap = '资产总计    23.05   22.10'
        key = '项目2020年3月31日2019年12月31日'
        self.assertIsNone(read_current({10:head,11:['2、母公司资产负债表',cap]},'assets',10,11,key))
        self.assertIsNone(read_current({10:head,11:[cap,cap]},'assets',10,11,key))
        self.assertIsNone(read_current({10:[*head[:2],'项目 2019年12月31日 2020年1月1日 调整数'],
                                        11:[cap]},'assets',10,11,key))
        self.assertIsNone(read_current({10:head,11:['少数股东权益  23.05  22.10']},'parent_equity',10,11,key))


if __name__=='__main__':
    unittest.main()
