import unittest
from datetime import date

from quant_core.ml_complete_audited_columns import audited_statement_cells


class Page:
    def __init__(self,*rows):
        self.rows=rows

    def get_text(self,kind=None,flags=0):
        if kind is None:
            return '\n'.join(t for _,_,t in self.rows)
        words=[(x,y,x+min(8*len(t),62),y+8,t) for x,y,t in self.rows]
        if kind=='words':
            return words
        return {'blocks':[{'lines':[{'bbox':w[:4],'spans':[{'text':w[4]}]} for w in words]}]}


class AuditedColumnsTest(unittest.TestCase):
    def read(self,pages,**options):
        return audited_statement_cells(pages,date(2024,6,30),basis='signed_prior',**options)

    def test_three_column_balance_distinguishes_opening_from_previous_close(self):
        data=[(20,15,'合并资产负债表'),(30,27,'2024年6月30日'),(25,40,'单位：人民币元'),
              (140,60,'期末余额'),(235,60,'期初余额'),(330,60,'2023年12月31日'),
              (10,86,'资产总计'),(144,86,'90.10'),(238,86,'123.45'),(336,86,'81.19')]
        a=self.read([Page(*data)])
        self.assertEqual([(i['part'],i['amt']) for i in a],[('2024-06-30','90.10'),('2023-12-31','81.19')])
        self.assertEqual((a[1]['opening_col'],a[1]['previous_close_col'],a[1]['opening_cny']),(2,3,'123.45'))
        self.assertTrue(a[1]['basis'].endswith('opening_cny=123.45|opening_col=2|previous_close_col=3'))
        period_words=[(x,y,'上期期末余额' if t=='2023年12月31日' else t) for x,y,t in data]
        self.assertFalse(self.read([Page(*period_words)]))
        annual=[(x,y,'2024年12月31日' if t=='2024年6月30日' else t) for x,y,t in period_words]
        source=audited_statement_cells([Page(*annual)],date(2024,12,31),basis='signed')
        self.assertEqual([(r['part'],r['amt']) for r in source],[('2024-12-31','90.10'),('2023-12-31','81.19')])
        self.assertFalse(self.read([Page(*[r for r in data if r[2]!='2024年6月30日'])]))
        self.assertFalse(self.read([Page(*[r for r in data if r[2]!='81.19'])]))
        self.assertFalse(self.read([Page(*data,(470,60,'调整前'))]))

    def test_annotated_balance_and_scope_change_across_pages(self):
        data=[(20,15,'合并资产负债表'),(25,32,'金额单位为人民币百万元'),
              (147,60,'2024年6月30日（未经审计）'),(300,60,'2023年12月31日（经审计）'),
              (10,85,'资产总计'),(155,85,'40'),(316,85,'35')]
        cont=Page((20,15,'合并资产负债表（续）'),(10,85,'负债合计'),(155,85,'22'),(316,85,'18'))
        parent=Page((20,15,'母公司资产负债表'),(10,85,'负债合计'),(155,85,'27'),(316,85,'19'))
        orphan=Page((10,85,'归属于母公司股东权益合计'),(155,85,'21'),(316,85,'13'))
        a=self.read([Page(*data),cont,parent,orphan])
        self.assertEqual([(r['term'],r['amt']) for r in a],[('assets','40000000'),('assets','35000000'),
                                                         ('liabilities','22000000'),('liabilities','18000000')])
        # An incompletely identified layout override cannot inherit the previous header.
        revised=Page((20,15,'合并资产负债表（续）'),(155,60,'调整后'),(10,85,'负债合计'),(155,85,'2'),(316,85,'1'))
        self.assertFalse(any(r['term']=='liabilities' for r in self.read([Page(*data),revised])))

    def test_flow_needs_cumulative_period_and_ordinary_revenue_scope(self):
        data=[(20,15,'合并利润表'),(35,27,'2024年半年度'),(25,41,'金额单位均为人民币元'),
              (150,61,'本期金额'),(300,61,'上期金额'),(10,91,'五、净利润'),(156,91,'123.45'),(308,91,'-34.56'),
              (10,120,'营业收入'),(156,120,'200.00'),(308,120,'150.00'),
              (10,151,'营业总收入'),(156,151,'245.00'),(308,151,'190.00')]
        a=self.read([Page(*data)])
        self.assertEqual([(r['term'],r['amt']) for r in a],[('profit','123.45'),('profit','-34.56')])
        self.assertEqual([r['amt'] for r in self.read([Page(*data)],allow_revenue=True) if r['term']=='revenue'],
                         ['200.00','150.00'])
        self.assertFalse(self.read([Page(*(t for t in data if t[2]!='2024年半年度'),(35,27,'2024年第二季度'))]))
        self.assertFalse(self.read([Page(*data,(42,35,'2024年第二季度'))]))
        self.assertFalse(self.read([Page(*(r for r in data if '人民币' not in r[2]))]))
        self.assertFalse(audited_statement_cells([Page(*data)],date(2024,6,30),basis=None))

    def test_opening_is_never_prior_date_and_conflicting_values_are_rejected(self):
        header=[(20,15,'合并资产负债表'),(35,27,'2024年6月30日'),(35,42,'单位：人民币元'),
                (147,60,'期末余额'),(300,60,'期初余额')]
        amounts=[(10,85,'资产总计'),(155,85,'40'),(316,85,'35')]
        self.assertFalse(self.read([Page(*(header+amounts))]))
        header[-1]=(300,60,'2023年12月31日')
        conflict=[(10,105,'资产总计'),(155,105,'49'),(316,105,'32')]
        self.assertFalse(self.read([Page(*(header+amounts+conflict))]))
