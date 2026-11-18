from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_core.annual_recovery_profit import _annual_layout, _four_col_current, _identity_page, _read_annual


class AnnualSourcePageTest(unittest.TestCase):
    def inspect(self,*,code='002688',scope='合并',current='125.00',prior='777.00',scale='元'):
        import fitz
        with TemporaryDirectory(dir='.') as folder:
            path=Path(folder)/'report.pdf'
            doc=fitz.open()
            page=doc.new_page()
            for x,y,txt in [(20,30,'股票代码：'+code),(20,48,'遵循企业会计准则'),(20,66,'记账本位币为人民币'),
                            (120,100,scope+'利润表'),(20,118,'单位：'+scale),(165,140,'2021年度'),
                            (345,140,'2020年度'),(20,175,'五、净利润'),(170,175,current),(350,175,prior),
                            (20,205,'归属于母公司股东的净利润'),(170,205,'115.00'),(350,205,'707.00')]:
                page.insert_text((x,y),txt,fontname='china-s',fontsize=8)
            doc.save(path);doc.close()
            job=('002688.SZ',date(2021,12,31),date(2022,4,1),'id','url',str(path),'a'*64,
                 '2026-11-01T00:00:00+00:00',{'profit':{Decimal('125'),Decimal('777')},
                  'parent_profit':{Decimal('115'),Decimal('707')}},[])
            return _read_annual(job)

    def test_signed_scope_year_and_column(self):
        rows=self.inspect()
        self.assertEqual([(r['term'],r['amount'],r['pdf_page']) for r in rows],
                         [('profit',Decimal('125'),1),('parent_profit',Decimal('115'),1)])
        self.assertTrue(all(r['identity_page']==1 and r['header_page']==1 for r in rows))

    def test_current_cannot_be_manufactured_from_comparative_or_wrong_issuer_and_unit(self):
        self.assertIsNone(self.inspect(current='177.00')[0]['amount'])
        for options in ({'scope':'母公司'},{'code':'003333'},{'scale':'万元'}):
            with self.subTest(options=options):
                self.assertTrue(all(r['amount'] is None for r in self.inspect(**options)))

    def test_issuer_profile_excludes_glossary_and_separates_companion_share_codes(self):
        class Sheet:
            def __init__(self,txt):
                self.txt=txt

            def get_text(self,sort=False):
                return self.txt

        pages=[Sheet('甲上市公司2022年度报告'),Sheet('术语表\n关联公司，股票代码：600000'),
               Sheet('第二节 公司简介\nA股       H股\n股票代码    000513       01513\n公司的中文名称 丽珠医药集团股份有限公司')]
        bodies=[p.txt.replace(' ','').replace('\n','') for p in pages]
        self.assertEqual(_identity_page(pages,bodies,'000513.SZ'),3)
        self.assertIsNone(_identity_page(pages,bodies,'600000.SH'))

    def test_explicit_year_roles_preserve_horizontal_and_wrapped_profit(self):
        roles=_annual_layout([(310,70,350,'2021年'),(430,65,470,'2020年(经重述)'),
                             (310,55,370,'本年发生额'),(430,55,490,'上年发生额'),
                             (40,100,160,'五、净利润(净亏损以“-”'),(25,118,110,'号填列)')],
                             date(2021,12,31))
        self.assertEqual([r[3] for r in roles[:4]],['2021年度','2020年度','本期发生额','上期发生额'])
        self.assertEqual(roles[4],(40,109,160,'五、净利润(净亏损以“-”号填列)'))

    def test_four_column_group_and_parent_are_bound_to_their_particular_years(self):
        locations=[(90,10,190,'合并及公司利润表'),(200,27,310,'金额单位:人民币元'),
                   (240,45,270,'本年数'),(460,45,490,'上年数'),
                   (185,56,215,'合并'),(295,56,325,'公司'),(405,56,435,'合并'),(515,56,545,'公司'),
                   (20,110,120,'五、净利润'),(182,111,218,'421.00'),(294,111,326,'199.50'),
                   (405,111,435,'559.10'),(514,111,546,'105.00')]
        self.assertEqual(_four_col_current(locations,2022)['profit'],{Decimal('421.00')})
        for i,new in [(6,(405,56,435,'公司')),(1,(200,27,310,'金额单位:人民币千元')),
                      (2,(440,45,470,'本年数'))]:
            broken=list(locations);broken[i]=new
            self.assertFalse(_four_col_current(broken,2022))
        self.assertFalse(_four_col_current(locations[:-1],2022)['profit'])

    def test_negative_profit_caption_and_parent_continuation_are_separate_rows(self):
        raw=[(20,64,150,'四、净(亏损)/利润'),(40,110,172,'1.归属于母公司股东的'),
             (60,131,145,'净(亏损)/利润')]
        adapted=_annual_layout(raw,date(2019,12,31))
        self.assertEqual(adapted[0][-1],'四、净利润')
        self.assertIn((40,131,172,'1.归属于母公司股东的净利润'),adapted)
        self.assertNotIn((60,131,145,'净利润'),adapted)
