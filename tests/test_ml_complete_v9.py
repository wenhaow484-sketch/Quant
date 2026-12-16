"""Synthetic time, version, period, amount and candidate-key controls for the V9 release."""
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from quant_core.ml_complete_filings import FIELD_TERM, quarter_end
from quant_core.ml_complete_market import EFFECTIVE
from quant_core.ml_complete_panel import apply_amounts, empty_revenue_pairs
from quant_core.ml_complete_print import period_columns, correction_cells, row_labels, book_from_columns
from quant_core.ml_complete_layouts import two_periods
from quant_core.ml_complete_queue import BITS
from quant_core.ml_coverage_queue import ROLES
from quant_core.ml_finance_panel import FEATURE_NAMES
from quant_core.ml_complete_release import save_reference


class Page:
    def __init__(self,text):
        self.text=text

    def get_text(self,**kwargs):
        return self.text


class VersionedAmounts(unittest.TestCase):
    def setUp(self):
        self.c=c=duckdb.connect()
        self.addCleanup(c.close)
        empty_revenue_pairs(c)
        values=dict(parent0=20,net0=12,parent_fy=-10,net_fy=8,equity=50,equity_py=70,assets=120,
                    assets_py=80,income=-2,income_py=-4,ocf=-2,liabilities=150,book=-10)
        terms=','.join(f'{values.get(k,"NULL")}::DOUBLE AS {k}' for k in ROLES)
        factors=','.join(f'NULL::DOUBLE AS {k}' for k in FEATURE_NAMES)
        c.execute(f"""CREATE TABLE g AS SELECT i ord,'X' security_id,'X' stock_code,'X' source_id,
            DATE '2021-10-29'+i::INT trade_date,DATE '2021-10-29'+i::INT signal_day,DATE '2021-09-30' report_period,
            DATE '2021-10-01' first_disclosure,DATE '2021-10-02' h0_tick,'general_only' kind,true general,
            true timely,true read_current,false parent_block,false equity_block,NULL::VARCHAR new_clock,
            NULL::DOUBLE parent_final,NULL::DOUBLE net_final,-10::DOUBLE cash_net,100::DOUBLE cap,
            {terms},{factors} FROM range(4) t(i)""")
        c.execute("""CREATE TABLE proofs(sid VARCHAR,part DATE,term VARCHAR,template VARCHAR,entity VARCHAR,pub DATE,
            last_day DATE,amt DOUBLE,route VARCHAR,carrier DATE,witness VARCHAR,received VARCHAR)""")
        for term,amt in [('parent_profit',30),('profit',40)]:
            c.execute("""INSERT INTO proofs VALUES('X','2020-09-30',?,'general_only',NULL,'2021-10-29','2021-10-31',?,
                'prior_column','2021-09-30','mock-page-3','2026-11-13')""",[term,amt])
        c.execute("""CREATE TABLE pieces(security_id VARCHAR,period DATE,tick DATE,role VARCHAR,compatible BOOL,
            amount DOUBLE,pub DATE,route VARCHAR,starts DATE,entity VARCHAR,kind VARCHAR)""")
        c.execute('CREATE TABLE guards9(security_id VARCHAR,period DATE,pub DATE,wide BOOL)')
        c.execute('CREATE TABLE returns5(Stkcd VARCHAR,Accper DATE,F053004C DOUBLE,F050204C DOUBLE)')
        c.execute('CREATE TABLE growth8(Stkcd VARCHAR,Accper DATE,F080603A DOUBLE,F081004B DOUBLE,F081301B DOUBLE)')

    def test_signed_features_and_disclosure_boundary(self):
        apply_amounts(self.c)
        rows=self.c.sql('SELECT ep,parent_roe_ttm,roa_ttm,bp,cash_profit,leverage,revenue_yoy FROM valued ORDER BY ord').fetchall()
        self.assertIsNone(rows[0][0])
        self.assertEqual(rows[1],(-.2,-1/3,-.2,-.1,-.2,1.25,.5))
        self.assertEqual(rows[2],rows[1])
        self.assertIsNone(rows[3][0])

    def test_real_zero_earnings_and_zero_denominators(self):
        self.c.execute('UPDATE g SET parent_fy=10,cap=100,equity_py=-1,cash_net=0,income_py=0')
        apply_amounts(self.c)
        self.assertEqual(self.c.execute('SELECT ep,parent_roe_ttm,cash_profit,revenue_yoy FROM valued WHERE ord=1').fetchone(),(0,None,None,None))

    def test_different_scope_and_ordered_version(self):
        self.c.execute("INSERT INTO guards9 VALUES ('X','2020-09-30','2021-10-30',false)")
        self.c.execute('UPDATE g SET ep=.25 WHERE ord=2')
        apply_amounts(self.c)
        self.assertEqual(self.c.execute('SELECT ep,parent_roe_ttm,roa_ttm FROM valued WHERE ord=2').fetchone(),(.25,None,-.2))

    def test_overlap_is_a_failure(self):
        self.c.execute("INSERT INTO proofs SELECT * FROM proofs WHERE term='profit'")
        with self.assertRaisesRegex(ValueError,'Overlapping'):
            apply_amounts(self.c)

    def test_financial_ordinary_revenue_requires_both_dated_amounts(self):
        self.c.execute("""UPDATE g SET kind='broker',general=false,income=NULL,income_py=NULL;
            INSERT INTO sector_pairs VALUES ('X','2021-09-30','2020-09-30','broker','issuer',
                '2021-10-29','2021-11-01',0,50,'2021-10-30');
            INSERT INTO proofs VALUES('X','2021-09-30','revenue','broker','issuer','2021-10-29','2021-10-31',0,
                'printed_sector_ordinary_revenue','2021-09-30','current-page','2026-11-13'),
                ('X','2020-09-30','revenue','broker','issuer','2021-10-29',NULL,50,
                'printed_sector_ordinary_revenue','2021-09-30','prior-page','2026-11-13')""")
        apply_amounts(self.c)
        self.assertEqual(self.c.execute('SELECT revenue_yoy FROM valued ORDER BY ord').fetchall(),[(None,),(-1.,),(-1.,),(None,)])
        self.c.execute("UPDATE proofs SET entity='other' WHERE term='revenue' AND part='2020-09-30'")
        apply_amounts(self.c)
        self.assertEqual(self.c.execute('SELECT count(revenue_yoy) FROM valued').fetchone(),(0,))

    def test_historical_identity_switch_and_months(self):
        self.assertEqual(EFFECTIVE,'2025-02-17')
        self.assertEqual(quarter_end('2020q1'),date(2020,3,31))
        self.assertEqual(quarter_end('2022q4'),date(2022,12,31))
        self.assertIsNone(quarter_end('2022q5'))
        self.assertEqual(sum(BITS.values()),255)


class FilingColumns(unittest.TestCase):
    def test_consolidated_and_parent_parallel_groups(self):
        header=['本集团              本公司','2021年  2020年  2021年  2020年','6月30日 12月31日 6月30日 12月31日']
        end=date(2021,6,30)
        self.assertEqual(two_periods(header,'balance',end,True),((0,end,'current'),(1,date(2020,12,31),'comparative')))
        self.assertEqual(two_periods(['本公司 本集团',*header[1:]],'balance',end,True)[0],(2,end,'current'))
        self.assertEqual(two_periods(header[:-1]+['6月30日 1月1日 6月30日 1月1日'],'balance',end,True),())
        self.assertEqual(two_periods(['项目 2021年6月30日 2021年1月1日'],'balance',end,False),((0,end,'current'),))

    def test_wrapped_issuer_parent_label_and_competing_lines(self):
        lines=[(8,'归属于母公司股东权益'),(8,'  250.00    70.00'),(8,'合计')]
        self.assertIn('归属于母公司股东权益合计',row_labels(lines,1,''))
        self.assertNotIn('归属于母公司股东权益合计',row_labels([lines[0],lines[1],(9,'合计')],1,''))

    def test_ordinary_equity_from_a_closed_issuer_bridge(self):
        periods=(date(2021,12,31),date(2020,12,31))
        parents={p:dict(part=str(p),amt=v,unit='元') for p,v in zip(periods,('100','-10'))}
        lines=['所有者权益：','股本     10.00    10.00','资本公积     30.00    30.00',
            '未分配利润     50.00    -50.00','其他权益工具     10.00     0.00','归属于母公司股东权益合计']
        section=[(1,s) for s in lines]
        self.assertEqual([float(x['amt']) for x in book_from_columns(section,periods,parents,'元')],[90,-10])
        self.assertEqual(book_from_columns(section[:4]+[(1,'其他未辨认的权益     2.00    2.00')]+section[4:],periods,parents,'元'),[])

    def test_ytd_and_closing_columns(self):
        self.assertEqual(period_columns(['2023年1-9月  2022年1-9月'],'income'),(date(2023,9,30),date(2022,9,30)))
        self.assertEqual(period_columns(['2023年7-9月  2022年7-9月'],'income'),())
        self.assertEqual(period_columns(['2023年12月31日  2022年12月31日'],'balance'),(date(2023,12,31),date(2022,12,31)))
        self.assertEqual(period_columns(['项目   2020.6.30   2019.12.31'],'balance'),(date(2020,6,30),date(2019,12,31)))
        self.assertEqual(period_columns(['期初调整后 2023年1月1日  2022年12月31日'],'balance'),())

    def test_after_change_requires_verified_column_and_amount_bridge(self):
        rows=['对2022年度合并财务报表的影响','2.合并利润表','单位：万元','项目 调整前 调整金额 调整后',
              '净利润    20.00      -30.00      -10.00','归属于母公司股东的净利润    10.00      -3.00      8.00',
              '母公司利润表','净利润    1.00      0.00      1.00']
        cells=correction_cells([Page('\n'.join(rows))],FIELD_TERM)
        self.assertEqual(len(cells),1)
        self.assertEqual((cells[0]['part'],cells[0]['term'],cells[0]['amt']),('2022-12-31','profit','-100000.00'))


class PublicationBoundary(unittest.TestCase):
    def test_pinned_panel_is_not_available_before_the_final_publication(self):
        from quant_core.ml_finance_data import _month_reference
        with patch('quant_core.ml_finance_data.read', return_value={'panel':{'path':'stage'}}), self.assertRaisesRegex(ValueError,'尚未发布'):
            _month_reference('2022-01','v9',object())

    def test_only_a_verified_release_is_shown_and_concurrent_edit_is_retained(self):
        from quant_core.workbench.reports import current_finance_version
        with TemporaryDirectory() as folder:
            root=Path(folder)
            target=root/'config'/'ml_complete_release_v9.json'
            target.parent.mkdir()
            target.write_text('{"panel":{"path":"partial"}}',encoding='utf-8')
            pins=json.loads(target.read_text(encoding='utf-8'))
            with patch('quant_core.workbench.reports.PROJECT_ROOT',root):
                self.assertEqual(current_finance_version(),'v8')
                save_reference(target,pins,'quality',{'path':'verified_quality'})
                self.assertEqual(current_finance_version(),'v8')
                save_reference(target,pins,'published',True)
                self.assertEqual(current_finance_version(),'v9')
                with self.assertRaisesRegex(ValueError,'不能替换'):
                    save_reference(target,pins,'panel',{'path':'different'})
                edited=dict(pins,another_task='present')
                target.write_text(json.dumps(edited),encoding='utf-8')
                with self.assertRaisesRegex(ValueError,'其他任务修改'):
                    save_reference(target,pins,'quality',{})
                self.assertEqual(json.loads(target.read_text(encoding='utf-8')),edited)
