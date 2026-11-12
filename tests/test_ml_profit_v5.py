from datetime import date
import unittest

import duckdb

from quant_core.ml_finance_data import load_month
from quant_core.ml_finance_history import label_matches
from quant_core.ml_profit_evidence import candidates,evidence
from quant_core.ml_profit_filings import printed_rows
from quant_core.ml_profit_panel import daily_delta,period_states
from quant_core.ml_profit_release import aggregate


def insert(con,table,**values):
    columns=','.join('"'+c+'"' for c in values)
    args=','.join('?' for _ in values)
    con.execute(f'INSERT INTO {table} ({columns}) VALUES ({args})',list(values.values()))


class SourceTests(unittest.TestCase):
    sid='000123.SZ'
    part='2021-12-31'
    day='2022-04-12'

    def setUp(self):
        self.con=duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.create_function('matches_subject',label_matches)
        head='Stkcd VARCHAR,Accper DATE,Typrep VARCHAR,IfCorrect VARCHAR,DeclareDate VARCHAR,src_member VARCHAR,src_start BIGINT'
        schemas={
            'lookup':'security_id VARCHAR,part DATE,term VARCHAR,member VARCHAR,pos BIGINT,first_disclosure DATE,flag VARCHAR,raw_present BOOLEAN,periodic BOOLEAN,declared VARCHAR',
            'FS_Comins':head+',B002000000 DECIMAL(30,2),B002000101 DECIMAL(30,2)',
            'FS_Combas':head+',A001000000 DECIMAL(30,2),A003100000 DECIMAL(30,2)',
            'FS_Comscfi':head+',D000101000 DECIMAL(30,2)',
            'panda':'security_id VARCHAR,stock_code VARCHAR,report_end DATE,announced_on DATE,if_adjusted INT,balance_check VARCHAR,current_assets DOUBLE,current_liabilities DOUBLE,reported_currency VARCHAR,reported_unit VARCHAR,accounting_standard VARCHAR,net_profit DOUBLE,parent_profit DOUBLE,total_assets DOUBLE,parent_equity DOUBLE,version_id VARCHAR,retrieved_at TIMESTAMPTZ',
            'events':'security_id VARCHAR,stated_period DATE,event_day DATE,state_role VARCHAR,ReportObject VARCHAR,AccountingSubjectCode VARCHAR,AccountingSubject VARCHAR,CorrectionDescription VARCHAR,SubjectType VARCHAR,link_status VARCHAR,amount_status VARCHAR,original_notice_day DATE,before_yuan DECIMAL(30,2),after_yuan DECIMAL(30,2),AnnouncementID VARCHAR,src_member VARCHAR,src_start BIGINT,CorrectionYear VARCHAR',
            'AEC_FinResAnn':'Symbol VARCHAR,Accper VARCHAR,DeclareDate DATE,AnnouncementID VARCHAR',
            'issuer_cells':'symbol VARCHAR,part VARCHAR,term VARCHAR,day DATE,value DECIMAL(30,2),page INT,"column" VARCHAR,document VARCHAR,url VARCHAR,received_at TIMESTAMPTZ,basis VARCHAR',
            'prior_cells':'stock_code VARCHAR,report_period VARCHAR,field VARCHAR,disclosure_date DATE,amount_cny DECIMAL(30,2),document_sha256 VARCHAR,pdf_page INT,"column" VARCHAR,pdf_received_at TIMESTAMPTZ,reason VARCHAR,issuer_check VARCHAR,scope VARCHAR,currency VARCHAR,accounting_standard VARCHAR,original_unit VARCHAR,independent_conflict BOOLEAN,evidence_issue VARCHAR,document_kind VARCHAR,period_basis VARCHAR',
            'guards':'security_id VARCHAR,report_period VARCHAR,day DATE,field VARCHAR,field_guard VARCHAR',
            'journal':'security_id VARCHAR,field VARCHAR,report_period VARCHAR,disclosure_date DATE',
            'old_facts':'security_id VARCHAR,part DATE,term VARCHAR,starts DATE,route VARCHAR,amount DOUBLE'}
        for table,schema in schemas.items():
            self.con.execute(f'CREATE TABLE {table} ({schema})')
        for term in ('profit','parent_profit'):
            insert(self.con,'lookup',security_id=self.sid,part=self.part,term=term,member='income',pos=1,
                   first_disclosure=self.day,flag='1',raw_present=True,periodic=True,declared=self.day)
        self.row=dict(Stkcd='000123',Accper=self.part,Typrep='A')
        insert(self.con,'FS_Comins',**self.row,IfCorrect='1',DeclareDate=self.day,src_member='income',
               src_start=1,B002000000=-20,B002000101=-16)
        self.snapshot=dict(security_id=self.sid,stock_code=self.sid,report_end=self.part,if_adjusted=0,
                           balance_check='pass',current_assets=90,current_liabilities=40,reported_currency='CNY',
                           reported_unit='元',accounting_standard='PRC_CAS',net_profit=-20,parent_profit=-16,version_id='one')
        insert(self.con,'panda',**self.snapshot,announced_on=self.day)

    def indirect(self,**override):
        row=dict(self.row,IfCorrect='0',D000101000=-20,src_member='cash',src_start=2)
        insert(self.con,'FS_Comscfi',**(row|override))

    def public(self,**override):
        x=dict(symbol=self.sid,part='2021q4',term='net_profit',day=self.day,value=-20,page=2,
               column='current',document='d'*64,basis='ytd')
        insert(self.con,'issuer_cells',**(x|override))

    def result(self):
        candidates(self.con)
        evidence(self.con)
        return self.con.sql('SELECT term,route,amt,last_signal_day FROM proofs ORDER BY term,route').fetchall()

    def test_report_flag_and_two_suppliers_alone_leave_both_unknown(self):
        self.assertEqual(self.result(),[])

    def test_cash_flow_confirms_loss_only_at_consolidated_scope(self):
        self.indirect()
        self.assertEqual(self.result(),[('profit','clean_indirect_cashflow',-20,None)])

    def test_parent_scope_or_corrected_indirect_table_cannot_confirm(self):
        self.indirect(Typrep='B')
        self.indirect(IfCorrect='1',DeclareDate=self.day)
        self.assertEqual(self.result(),[])

    def test_same_day_panda_conflict_blocks_direct_print_and_alternate(self):
        self.indirect();self.public()
        insert(self.con,'panda',**(self.snapshot|{'net_profit':-18,'version_id':'two'}),announced_on=self.day)
        self.assertEqual(self.result(),[])

    def test_same_day_official_disagreement_blocks_other_matching_suppliers(self):
        self.indirect();self.public(value=-19)
        self.assertEqual(self.result(),[])

    def test_distinct_future_amount_ends_interval_but_same_amount_does_not(self):
        self.indirect()
        insert(self.con,'panda',**(self.snapshot|{'if_adjusted':1}),announced_on='2022-10-03')
        insert(self.con,'panda',**(self.snapshot|{'if_adjusted':1,'net_profit':-21}),announced_on='2023-02-10')
        self.assertEqual(self.result()[0][-1],date(2023,2,10))

    def test_later_printed_comparison_cannot_backdate_or_mask_original_conflict(self):
        self.indirect()
        self.public(day='2023-03-31',column='comparative',value=-14)
        self.assertEqual(self.result(),[('profit','clean_indirect_cashflow',-20,date(2023,3,31))])

    def test_explicit_dated_after_requires_single_direction_and_correct_owner(self):
        x=dict(security_id=self.sid,stated_period=self.part,event_day=self.day,state_role='A',ReportObject='2',
               AccountingSubjectCode='B002000101',AccountingSubject='归属于母公司所有者的净利润',
               CorrectionDescription='1',SubjectType='2',link_status='matched_id',amount_status='exact',
               original_notice_day=self.day,before_yuan=-12,after_yuan=-16,AnnouncementID='a',src_member='aec',src_start=4)
        insert(self.con,'events',**x)
        insert(self.con,'AEC_FinResAnn',Symbol='000123',Accper='2021',DeclareDate=self.day,AnnouncementID='a')
        self.assertEqual(self.result(),[('parent_profit','same_day_directed_after',-16,None)])

    def test_unordered_change_keeps_printed_field_blocked(self):
        self.public()
        insert(self.con,'events',security_id=self.sid,stated_period=self.part,event_day=self.day,
               state_role='A',ReportObject='2',AccountingSubject='净利润',before_yuan=-10,after_yuan=-12)
        self.assertEqual(self.result(),[])

    def test_duplicate_cash_statement_and_unit_mismatch_do_not_qualify(self):
        self.indirect()
        self.indirect(src_start=3)
        self.con.execute("UPDATE panda SET reported_unit='万元'")
        self.assertEqual(self.result(),[])


class WindowTests(unittest.TestCase):
    def test_late_component_expiry_250_days_and_signed_amounts(self):
        with duckdb.connect() as c:
            c.execute("""CREATE TABLE periods AS SELECT 'S' security_id,DATE '2023-09-30' period,
                DATE '2024-06-04' tick,DATE '2024-06-10' through_day""")
            c.execute("""CREATE TABLE pieces AS SELECT p.*,role,CASE WHEN role IN ('parent_fy','net_fy') THEN DATE '2022-12-31'
                WHEN role IN ('parent4','net4','equity_py','assets_py') THEN DATE '2022-09-30' ELSE period END part,
                CASE WHEN role LIKE 'parent%' THEN 'parent_profit' WHEN role LIKE 'net%' THEN 'profit' ELSE role END term,
                value::DOUBLE amount,true compatible,NULL::VARCHAR route FROM periods p,
                (VALUES ('parent0',10),('parent_fy',NULL),('parent4',6),('net0',2),('net_fy',NULL),('net4',3),
                        ('equity',10),('equity_py',10),('assets',20),('assets_py',20)) t(role,value)""")
            c.execute("""CREATE TABLE proofs AS SELECT 'S' security_id,DATE '2022-12-31' part,term,amt::DOUBLE amt,
                DATE '2024-06-04' pub,DATE '2024-06-07' last_signal_day,'targeted_filing' route,'doc' witness
                FROM (VALUES ('parent_profit',-4),('profit',-1)) t(term,amt)""")
            period_states(c)
            c.execute("""CREATE TABLE audit AS SELECT p.security_id,'S' stock_code,d::DATE trade_date,d::DATE signal_day,
                p.period report_period,p.tick h0_tick,true read_current,true on_time,'general_only' kind,
                DATE '2023-10-20' first_disclosure,80.0 usable_cap,NULL::DOUBLE parent_amount,NULL::DOUBLE net_amount,
                NULL::DOUBLE eq_end,NULL::DOUBLE eq_prior,NULL::DOUBLE asset_end,NULL::DOUBLE asset_prior,
                NULL::DOUBLE ep,NULL::DOUBLE parent_roe_ttm,NULL::DOUBLE roa_ttm
                FROM periods p, range(DATE '2024-06-04',DATE '2024-06-10',INTERVAL '1 day') dates(d)""")
            daily_delta(c)
            rows=c.sql('SELECT trade_date,ep,parent_roe_ttm,roa_ttm FROM delta ORDER BY trade_date').fetchall()
            self.assertTrue(rows)
            self.assertTrue(all(r[1]==0 and r[2]==0 and r[3]<0 for r in rows))
            self.assertEqual(rows[0][0],date(2024,6,5))
            self.assertEqual((rows[-1][0]-date(2023,9,30)).days,250)
            self.assertIsNone(c.sql("SELECT new_parent FROM states WHERE tick=DATE '2024-06-08'").fetchall()[0][0])

    def test_printed_scope_unit_and_comparative_role(self):
        class Page:
            def get_text(self,sort=True):
                return ('5、合并年初到报告期末利润表\n单位：元\n项目 本期发生额 上期发生额\n'
                        '五、净利润（净亏损以“－”号填列）  -12.00  15.00\n'
                        '1.归属于母公司所有者的净利润  0.00  -1.00\n'
                        '6、母公司利润表\n单位：元\n净利润  90.00  95.00')
        rows=printed_rows([Page()],{'quarter':'2023q3'},confirmed_basis=True)
        self.assertEqual({(r['field'],r['report_period']):r['amount_cny'] for r in rows},
                         {('net_profit','2023q3'):'-12.00',('net_profit','2022q3'):'15.00',
                          ('parent_profit','2023q3'):'0.00',('parent_profit','2022q3'):'-1.00'})
        self.assertEqual(printed_rows([Page()],{'quarter':'2023q3'},confirmed_basis=False),[])

    def test_unsupported_release_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'unknown ML'):
            load_month('2024-01',settings=object(),version='unpublished')

    def test_opening_date_or_reversed_balance_columns_cannot_be_used_as_the_close(self):
        class Page:
            def __init__(self,header):
                self.header=header
            def get_text(self,sort=True):
                return '1、合并资产负债表\n单位：元\n项目 '+self.header+'\n资产总计  509.00  810.00'
        item={'quarter':'2023q3'}
        for header in ('2022年12月31日 2023年9月30日','2023年1月1日 2022年12月31日'):
            self.assertEqual(printed_rows([Page(header)],item,confirmed_basis=True),[])
        hits=printed_rows([Page('2023年09月30日 2022年12月31日')],item,confirmed_basis=True)
        self.assertEqual([(x['column'],x['amount_cny']) for x in hits],[('current','509.00')])

    def test_zero_eligible_month_has_no_percentage(self):
        from unittest.mock import Mock
        def receipt(n):
            return {'statistics':{'coverage':[dict(pool='price_volume',factor='ep',before=0,after=n,added=n,denominator=n)]}}
        reader=Mock()
        reader.json.side_effect={'panel':{'months':{'2021-01':'a','2021-02':'b'}},'a':receipt(0),'b':receipt(1)}.__getitem__
        summary,months=aggregate(reader,{'panel':'panel'})
        self.assertIsNone(months[0]['after_pct'])
        self.assertEqual(summary[0]['after_pct'],100)
