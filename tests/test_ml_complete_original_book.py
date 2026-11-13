from datetime import date
import unittest
from unittest.mock import patch

from quant_core.ml_complete_original_book import _one_column_closure


class Page:
    def __init__(self,entries):
        self.entries=entries

    def get_text(self,kind,flags=0):
        if kind=='words':
            return [(x,y,x+30,y+8,t) for x,y,t in self.entries]
        assert kind=='dict'
        return {'blocks':[{'lines':[{'bbox':(x,y,x+30,y+8),'spans':[{'text':t}]} for x,y,t in self.entries]}]}


class OriginalBookTest(unittest.TestCase):
    def review(self,treasury_x,*,amt='155.00',extra=()):
        sheet=[(15,15,'所有者权益：'),(15,30,'股本'),(135,30,'100.00'),(255,30,'80.00'),
               (15,48,'其他权益工具'),(15,66,'资本公积'),(135,66,'60.00'),(255,66,'55.00'),
               (15,84,'减：库存股'),(treasury_x,80,'11.00'),(15,102,'其他综合收益'),(135,102,'2.00'),(255,102,'1.00'),
               (15,120,'未分配利润'),(135,120,'4.00'),(255,120,'2.00'),(15,138,'归属于母公司所有者权益合计')]
        sheet.extend(extra)
        # The actual header/local subtotal geometry is checked independently by
        # _column_order; isolate just the single-amount placement here.
        with patch('quant_core.ml_complete_original_book._column_order',return_value=('current','comparative')):
            return _one_column_closure([Page([]),Page(sheet)],{'page':2,'amt':amt},date(2022,6,30))

    def test_treasury_requires_the_current_physical_column_and_exact_closure(self):
        self.assertEqual(str(self.review(135)['ordinary']),'155.00')
        self.assertIsNone(self.review(255))
        self.assertIsNone(self.review(135,amt='156.00'))
        self.assertIsNone(self.review(135,extra=[(135,48,'9.00')]))
        self.assertIsNone(self.review(135,extra=[(15,56,'未识别权益科目')]))
