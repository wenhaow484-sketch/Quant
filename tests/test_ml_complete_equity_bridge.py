import unittest
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from quant_core.bulk_month import fingerprint
from quant_core.ml_complete_equity_bridge import _receipt_stores, _source_pdf, printed_book, reconcile_rows


def sample_rows():
    return [(1,'所有者权益：'),(1,'股本   80.00    60.00'),(1,'资本公积   20.00    20.00'),
            (1,'其他权益工具   30.00    12.00'),(1,'其中：优先股   19.00    5.00'),
            (1,'永续债   11.00    7.00'),(1,'减：库存股   2.00    1.00'),
            (1,'未分配利润   -5.00    10.00'),(1,'归属于母公司所有者权益合计   123.00    101.00')]


class EquityBridgeTest(unittest.TestCase):
    def parent(self,amt):
        return dict(amt=amt,unit='元',part='2023-09-30',page=1,term='parent_equity',side='current')

    def test_subcomponents_of_instrument_are_only_deducted_once(self):
        checked=reconcile_rows(sample_rows(),('current','opening'),self.parent('123.00'))
        self.assertEqual((checked['ordinary'],checked['nonordinary'],checked['method']),
                         (Decimal('93.00'),Decimal('30.00'),'explicit_instrument'))
        swapped=reconcile_rows(sample_rows(),('comparative','current'),self.parent('101.00'))
        self.assertEqual((swapped['column_number'],swapped['ordinary']),(2,Decimal('89.00')))

    def test_blank_is_only_usable_when_every_component_closes(self):
        sect=sample_rows()
        sect[3:6]=[(1,'其他权益工具'),(1,'其中：优先股'),(1,'永续债')]
        self.assertIsNone(reconcile_rows(sect,('current','comparative'),self.parent('123.00')))
        ok=reconcile_rows(sect,('current','comparative'),self.parent('93.00'))
        self.assertEqual((ok['method'],ok['ordinary'],ok['nonordinary']),
                         ('reconciled_components',Decimal('93'),Decimal('0')))
        for extra in ('未知科目   1.00    2.00','资本公积','未知数字或页脚','母公司资产负债表',
                      '资本溢价   5.00    8.00','4.00'):
            self.assertIsNone(reconcile_rows(sect[:-1]+[(1,extra)]+sect[-1:],('current','comparative'),self.parent('93')))

    def test_negative_instrument_or_conflicting_children_is_blocked(self):
        for index,text,amt in [(3,'其他权益工具   -30.00    12.00','63'),
                               (5,'永续债   50.00    7.00','123'),(3,'其他权益工具','93')]:
            sect=sample_rows()
            sect[index]=(1,text)
            self.assertIsNone(reconcile_rows(sect,('current','comparative'),self.parent(amt)))

    def test_native_pdf_and_scope_boundary(self):
        try:
            import fitz
        except ImportError:
            self.skipTest('PyMuPDF not installed')
        def create(scope):
            doc=fitz.open()
            page=doc.new_page()
            for x,y,t in [(80,30,scope+'资产负债表'),(180,60,'2023年9月30日'),(345,60,'2022年12月31日'),
                           (20,75,'单位：人民币元'),(20,100,'所有者权益：'),(20,125,'股本'),(190,125,'80.00'),
                           (350,125,'60.00'),(20,150,'资本公积'),(190,150,'20.00'),(350,150,'20.00'),
                           (20,175,'未分配利润'),(190,175,'30.00'),(350,175,'12.00'),
                           (20,200,'归属于母公司所有者权益合计'),(190,200,'130.00'),(350,200,'92.00')]:
                page.insert_text((x,y),t,fontname='china-s',fontsize=8)
            return doc
        with create('母公司') as doc:
            self.assertIsNone(printed_book(doc,self.parent('130'),date(2023,9,30)))
        with create('合并') as doc:
            self.assertEqual(printed_book(doc,self.parent('130'),date(2023,9,30))['ordinary'],Decimal('130.00'))

    def test_closure_and_campaign_resolve_only_the_pinned_pdf_edition(self):
        with TemporaryDirectory(dir='.') as tmp:
            reader=SimpleNamespace(settings=SimpleNamespace(raw=Path(tmp)),file=lambda ref:ref['path'],
                json=lambda ref:{'dependencies':{'engine':'a','directory':'idx','prior_filings':'base'}})
            deps={'campaign':'pinned-run','plan':'p','local':'l'}
            stores=_receipt_stores(reader,{'filing_campaign':'pinned-run'},{'dependencies':deps})
            self.assertEqual([s.name for s in stores],
                             [fingerprint({'engine':'a'}),fingerprint({'stage':fingerprint(deps),'parser':{'engine':'a'}})])
            with self.assertRaises(ValueError):
                _receipt_stores(reader,{'filing_campaign':'different'},{'dependencies':deps})
            sid,pub,url='test',date(2023,10,1),'dated/url'
            did=fingerprint([sid,str(pub),url])
            def write(p,rec):
                p.parent.mkdir(parents=True,exist_ok=True)
                p.write_text(json.dumps(rec),encoding='utf-8')
            meta=dict(sid=sid,pub=str(pub),url=url,status='located_fields',kind='corrected_report')
            old=dict(path='old.pdf',sha256='old')
            valid=dict(path='new.pdf',sha256='correct')
            known=[s/'receipts'/did[:2]/(did+'.json') for s in stores]
            sidecar=stores[0].parent.parent/'pdf_by_url'/did[:2]/(did+'.json')
            write(known[0],dict(meta,document=old))
            write(known[1],dict(meta,document=valid))
            args=(reader,stores,did,sid,pub,url,'correct')
            self.assertEqual(_source_pdf(*args),'new.pdf')
            known[1].unlink()
            write(sidecar,dict(url=url,document=valid))
            self.assertEqual(_source_pdf(*args),'new.pdf')
            write(sidecar,dict(url=url,document=old))
            with self.assertRaises(ValueError):
                _source_pdf(*args)
