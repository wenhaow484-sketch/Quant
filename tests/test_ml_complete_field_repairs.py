import unittest
from datetime import date

from quant_core.ml_complete_field_repairs import verify_printed_cells, _source_interval


class Page:
    def __init__(self, *items, words=()):
        self.items = items
        self.words = words

    def get_text(self, kind, flags=0):
        if kind=='words':
            return self.words
        assert kind == 'dict'
        lines = []
        for left, top, text in self.items:
            lines.append(dict(bbox=(left, top, left+min(len(text)*5, 78), top+6),
                              dir=(1, 0), spans=[{'text':text}]))
        return {'blocks':[{'lines':lines}]}


class PrintedColumnsTest(unittest.TestCase):
    def cell(self, term, amt, page, side='current'):
        part = '2024-09-30' if side=='current' else ('2023-09-30' if term=='profit' else '2023-12-31')
        return dict(term=term, amt=str(amt), side=side, page=page, unit='元', part=part)

    def test_staggered_date_labels_are_read_in_physical_column_order(self):
        doc = [Page((130,30,'合并利润表'), (300,60,'2023年1-9月'), (155,66,'2024年1-9月'),
                    (10,100,'五、净利润'), (155,100,'14.00'), (300,100,'32.00'))]
        right = self.cell('profit', '14', 1)
        wrong = self.cell('profit', '32', 1)
        old = self.cell('profit', '32', 1, 'comparative')
        ok,bad = verify_printed_cells(doc,[right,wrong,old],date(2024,9,30))
        self.assertEqual(ok, [right,old])
        self.assertEqual(bad[0]['reason'], 'amount_does_not_match_physical_column')
        pair = [wrong,self.cell('profit','14',1,'comparative')]
        revised,bad = verify_printed_cells(doc,pair,date(2024,9,30),repair_swapped_columns=True)
        self.assertEqual([v['amt'] for v in revised],['14.00','32.00'])
        self.assertTrue(all(v['basis'].endswith('physical_column_swap') for v in revised))
        self.assertFalse(bad)

    def test_watermark_and_page_turn_do_not_extend_group_scope(self):
        doc = [Page((80,20,'合并资产负债表'), (150,40,'2024年6月30日'), (300,40,'2023年12月31日')),
               Page((90,40,'母公司资产负债表'), (535,40,'年半'), (150,60,'2024年6月30日'),
                    (300,60,'2023年12月31日')),
               Page((15,60,'负债合计'), (150,60,'401.11'), (300,60,'299.10'))]
        cell = dict(self.cell('liabilities','401.11',3),part='2024-06-30')
        ok,bad = verify_printed_cells(doc,[cell],date(2024,6,30))
        self.assertFalse(ok)
        self.assertEqual(bad[0]['reason'],'parent_or_other_statement')

    def test_ordinary_equity_requires_explicit_component_and_dated_current_column(self):
        doc = [Page((70,25,'合并资产负债表'), (150,40,'2024年9月30日'), (300,40,'2024年1月1日')),
               Page((15,60,'其他权益工具'), (150,60,'15.00'), (300,60,'12.00'),
                    (15,90,'归属于母公司所有者权益合计'), (150,90,'140.00'), (300,90,'100.00'))]
        good = self.cell('ordinary_book','125',2)
        wrong = self.cell('ordinary_book','140',2)
        opening = self.cell('parent_equity','100',2,'comparative')
        ok,bad = verify_printed_cells(doc,[good,wrong,opening],date(2024,9,30))
        self.assertEqual(ok,[good])
        self.assertEqual([r['reason'] for r in bad],
                         ['amount_does_not_match_physical_column','opening_is_not_previous_close'])

    def test_a_later_edition_never_replaces_the_unexpired_original(self):
        pub,last,newer = date(2021,2,1),date(2021,3,1),date(2021,3,2)
        source = [(pub,0,'pass','first',150),(newer,1,'pass','second',160)]
        self.assertEqual(_source_interval('assets',source,[(160,8,8)],pub,last,8),
                         (150,160,'first','second'))
        with self.assertRaises(ValueError):
            _source_interval('assets',source,[(160,8,8)],pub,date(2021,3,3),8)
        with self.assertRaises(ValueError):
            _source_interval('assets',source+[source[-1]],[(160,8,8)],pub,last,8)

    def test_profit_caption_and_last_decimal_can_wrap(self):
        head = [(80,20,'合并利润表'), (150,45,'2024年1-9月'), (300,45,'2023年1-9月')]
        for data,amount in [
                ([(10,78,'1.归属于母公司股东的'),(10,94,'净利润(净亏损以“-”号填'),
                  (150,94,'123.45'), (300,94,'100.00')], '123.45'),
                ([(10,94,'五、净利润'),(150,94,'123.4'),(170,105,'5'),(300,94,'100.00')],'123.4')]:
            ok,bad = verify_printed_cells([Page(*(head+data))],[self.cell('profit',amount,1)],date(2024,9,30))
            self.assertFalse(ok)
            self.assertTrue(bad)

    def test_heading_and_column_dates_on_different_pages(self):
        doc = [Page((65,720,'合并利润表')),Page((15,85,'项目'),(150,85,'2024年前三季度'),
                    (300,85,'2023年前三季度'),(10,120,'五、净利润'),(150,120,'250.00'),(300,120,'150.00'))]
        candidate = self.cell('profit','250',2)
        ok,bad = verify_printed_cells(doc,[candidate],date(2024,9,30))
        self.assertEqual(ok,[candidate])
        self.assertFalse(bad)
        # An amount already present under the heading is evidence of another header,
        # so a new page cannot retrospectively supply that statement's dates.
        doc[0]=Page((65,660,'合并利润表'),(180,700,'63.00'))
        self.assertTrue(verify_printed_cells(doc,[candidate],date(2024,9,30))[1])

    def test_indented_label_with_short_left_aligned_continuation(self):
        doc=[Page((70,20,'合并现金流量表'),(150,40,'2024年前三季度'),(300,40,'2023年前三季度'),
                  (42,90,'经营活动产生的现金流量净'),(10,106,'额'),(150,98,'80.00'),(300,98,'30.00'))]
        candidate=self.cell('ocf','80',1)
        self.assertEqual(verify_printed_cells(doc,[candidate],date(2024,9,30))[0],[candidate])

    def test_separate_word_bounds_required_for_two_values_in_one_line(self):
        items=[(75,20,'合并利润表'),(150,40,'2024年前三季度'),(200,40,'2023年前三季度'),
               (10,90,'其中:营业收入'),(150,90,'12.00 56.00')]
        docs=[Page(*items,words=[(150,90,172,96,'12.00'),(180,90,205,96,'56.00')])]
        candidate=self.cell('revenue','12',1)
        self.assertEqual(verify_printed_cells(docs,[candidate],date(2024,9,30))[0],[candidate])
        self.assertTrue(verify_printed_cells([Page(*items)],[candidate],date(2024,9,30))[1])


if __name__ == '__main__':
    unittest.main()
