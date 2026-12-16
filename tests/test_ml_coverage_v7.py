"""不连接网络或用户数据库的 V7 回归。证券、金额、披露与更正日期均为合成。"""
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from quant_core.ml_coverage_panel import calculate,use_proofs
from quant_core.ml_coverage_queue import ROLES,SLOTS,collect_needs
from quant_core.ml_coverage_evidence import statement_proofs
from quant_core.ml_finance_history import label_matches
from quant_core.legacy_campaigns.ml_coverage_release import export


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.c=duckdb.connect()
        self.addCleanup(self.c.close)
        c=self.c
        numeric=list(ROLES)+['cash_net','parent_ttm','net_ttm']+['old_'+f for f in SLOTS]
        c.execute("""CREATE TABLE base(ord INT,security_id VARCHAR,stock_code VARCHAR,signal_day DATE,report_period DATE,
          first_disclosure DATE,h0_tick DATE,general BOOL,timely BOOL,read_current BOOL,price_volume_valid BOOL,
          parent_block BOOL,equity_block BOOL,ok5 BOOL,cap DOUBLE,"""+','.join(k+' DOUBLE' for k in numeric)+')')
        c.execute("""INSERT INTO base(ord,security_id,stock_code,signal_day,report_period,first_disclosure,h0_tick,general,timely,
            read_current,price_volume_valid,parent_block,equity_block,ok5,cap) SELECT i,'X','X',DATE '2023-10-20'+i,
            DATE '2023-09-30',DATE '2023-10-19',DATE '2023-10-20',true,true,true,true,false,false,false,100
            FROM range(0,5) a(j),LATERAL (SELECT j::INT i)""")
        c.execute("""CREATE TABLE pieces(security_id VARCHAR,period DATE,tick DATE,role VARCHAR,compatible BOOL,part DATE,
            route VARCHAR,starts DATE,amount DOUBLE)""")
        c.execute("""CREATE TABLE book_source(symbol VARCHAR,period DATE,a_member VARCHAR,a_offset BIGINT,disclosed DATE,parent DOUBLE)""")
        c.execute("""CREATE TABLE market(security_id VARCHAR,stock_code VARCHAR,signal_day DATE,decision VARCHAR,direct_cap DOUBLE)""")
        c.execute("""CREATE TABLE proofs(security_id VARCHAR,part DATE,term VARCHAR,pub DATE,amt DOUBLE,route VARCHAR,
            member VARCHAR,locator VARCHAR,witness VARCHAR,last_signal_day DATE)""")
        c.execute('CREATE TABLE scope_guards(security_id VARCHAR,period DATE,pub DATE,wide_scope BOOL)')

    def proof(self,role,part,term,pub,amt,end=None):
        self.c.execute("""INSERT INTO pieces VALUES ('X','2023-09-30','2023-10-20',?,true,?,NULL,NULL,NULL)""",[role,part])
        self.c.execute("INSERT INTO proofs VALUES ('X',?,?,?,?,'test','member','1','doc',?)",[part,term,pub,amt,end])

    def values(self,col):
        use_proofs(self.c);calculate(self.c)
        return [v[0] for v in self.c.sql('SELECT '+col+' FROM scored ORDER BY ord').fetchall()]

    def test_later_comparison_never_fills_before_its_disclosure_or_after_expiry(self):
        self.c.execute('UPDATE base SET parent0=-5,parent_fy=12,equity=20,equity_py=20')
        self.proof('parent4','2022-09-30','parent_profit','2023-10-21',13,'2023-10-23')
        self.assertEqual(self.values('ep'),[None,None,-.06,-.06,None])
        self.assertEqual(self.c.sql('SELECT parent_roe_ttm FROM scored WHERE ord=2').fetchall()[0][0],-.3)

    def test_scope_change_truncates_components_and_preserves_old_values(self):
        self.c.execute('UPDATE base SET income=15,old_revenue_yoy=CASE WHEN ord=4 THEN .2 END')
        self.proof('income_py','2022-09-30','revenue','2023-10-20',20)
        self.c.execute("INSERT INTO scope_guards VALUES ('X','2022-09-30','2023-10-22',true)")
        self.assertEqual(self.values('revenue_yoy'),[None,-.25,-.25,None,.2])

    def test_zero_and_negative_cash_profit_with_indirect_legacy_input(self):
        self.c.execute('UPDATE base SET ok5=true,cash_net=CASE ord WHEN 0 THEN -2 WHEN 1 THEN 0 ELSE 2 END,ocf=CASE WHEN ord=2 THEN 0 ELSE -3 END')
        self.assertEqual(self.values('cash_profit'),[-1.5,None,0,-1.5,-1.5])

    def test_new_book_reconciles_to_parent_and_zero_market_cap_keeps_null(self):
        self.c.execute("UPDATE base SET equity=CASE WHEN ord=2 THEN 9 ELSE -12 END,cap=CASE WHEN ord=3 THEN NULL ELSE 100 END")
        self.c.execute("INSERT INTO book_source VALUES ('X','2023-09-30','A',5,'2023-10-19',-12)")
        self.c.execute("INSERT INTO proofs VALUES ('X','2023-09-30','ordinary_book','2023-10-19',-12,'bridge','A','5','dated',NULL)")
        self.assertEqual(self.values('bp'),[-.12,-.12,None,None,-.12])

    def test_wrong_template_expired_amount_and_duplicate_source(self):
        self.c.execute('UPDATE base SET income=7')
        self.proof('income_py','2022-09-30','revenue','2023-10-20',9)
        self.c.execute("UPDATE pieces SET compatible=false")
        self.assertEqual(self.values('revenue_yoy'),[None]*5)
        self.c.execute("UPDATE pieces SET compatible=true,route='version_expired',starts=DATE '2023-10-22'")
        self.assertEqual(self.values('revenue_yoy'),[None]*5)
        self.c.execute("UPDATE pieces SET route=NULL")
        self.c.execute('INSERT INTO proofs SELECT * FROM proofs')
        with self.assertRaisesRegex(ValueError,'overlapping'):
            use_proofs(self.c)

    def test_roe_requires_positive_endpoints_and_ttm_requires_all_three_amounts(self):
        self.c.execute('UPDATE base SET equity=-10,equity_py=20,parent_fy=5')
        self.proof('parent0','2023-09-30','parent_profit','2023-10-19',2)
        self.assertEqual(self.values('ep'),[None]*5)
        self.c.execute('UPDATE base SET parent4=7')
        self.assertEqual(self.values('ep'),[0]*5)
        self.assertEqual(self.c.sql('SELECT count(parent_roe_ttm) FROM scored').fetchall()[0][0],0)

    def test_priority_counts_same_key_only_once_for_eight(self):
        self.c.execute('ALTER TABLE base ADD COLUMN trade_date DATE')
        self.c.execute('UPDATE base SET '+','.join('old_'+f+'=1' for f in SLOTS if f not in ('ep','parent_roe_ttm'))+
                       ',parent0=2,parent_fy=3,equity=5,equity_py=5')
        cols='security_id VARCHAR,stock_code VARCHAR,part DATE,term VARCHAR'
        self.c.execute('CREATE TABLE batches('+cols+',n BIGINT,eligible BIGINT,eight_opportunity BIGINT)')
        self.c.execute('CREATE TABLE factor_batches('+cols+',factor VARCHAR,n BIGINT,eligible BIGINT,factor_opportunity BIGINT)')
        self.c.execute('CREATE TABLE carriers(security_id VARCHAR,stock_code VARCHAR,report_period DATE,first_disclosure DATE,part DATE,term VARCHAR,n BIGINT,eligible BIGINT)')
        collect_needs(self.c)
        self.assertEqual(self.c.sql('SELECT part,term,n,eight_opportunity FROM batches').fetchall(),[(date(2022,9,30),'parent_profit',5,5)])
        self.assertEqual(self.c.sql('SELECT sum(factor_opportunity) FROM factor_batches').fetchall()[0][0],10)


class StatementEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.c=duckdb.connect()
        self.addCleanup(self.c.close)
        c=self.c
        c.create_function('q7_subject',label_matches)
        schemas={
            'FS_Comscfi':'Stkcd VARCHAR,Accper DATE,D000101000 DECIMAL(30,2),src_member VARCHAR,src_start INT,Typrep VARCHAR,IfCorrect VARCHAR,DeclareDate VARCHAR',
            'FN_FN046':'Stkcd VARCHAR,Accper DATE,Typrep VARCHAR,SubjectCode VARCHAR,Fn04607 DOUBLE,Fn04643 DOUBLE,src_member VARCHAR,src_start INT,DataSources VARCHAR',
            'FS_Combas':'Stkcd VARCHAR,Accper DATE,Typrep VARCHAR,IfCorrect VARCHAR,DeclareDate VARCHAR',
            'AEC_FinResAnn':'Symbol VARCHAR,Accper VARCHAR,DeclareDate VARCHAR,AnnouncementID VARCHAR',
            'fs':'security_id VARCHAR,part DATE,term VARCHAR,pub DATE,declared VARCHAR,flag VARCHAR,code VARCHAR,amt DECIMAL(30,2),member VARCHAR,pos INT,date_member VARCHAR',
            'events':'security_id VARCHAR,event_day DATE,stated_period DATE,ReportObject VARCHAR,state_role VARCHAR,AnnouncementID VARCHAR,link_status VARCHAR,AccountingSubjectCode VARCHAR,AccountingSubject VARCHAR,src_member VARCHAR',
            'reviewed':'security_id VARCHAR,part DATE','subjects':'security_id VARCHAR,part DATE,term VARCHAR,pub DATE,matches_after BOOL',
            'requested':'security_id VARCHAR,part DATE,term VARCHAR','regular':'symbol VARCHAR,period DATE',
            'dates':'symbol VARCHAR,period DATE,pub DATE,member VARCHAR',
            'snapshots':'security_id VARCHAR,part DATE,term VARCHAR,pub DATE,if_adjusted INT,versions INT,compatible BOOL,amt DOUBLE,version_id VARCHAR,retrieved_at TIMESTAMPTZ',
            'proposals':'security_id VARCHAR,part DATE,term VARCHAR,pub DATE,amt DOUBLE,route VARCHAR,member VARCHAR,locator VARCHAR,witness VARCHAR,received_at TIMESTAMPTZ',
        }
        for name,cols in schemas.items(): c.execute(f'CREATE TABLE {name}({cols})')
        c.execute("""INSERT INTO fs VALUES ('X','2020-12-31','parent_profit','2021-03-01','2021-05-07','1',
            'B002000101',-5,'income',2,'actual-disclosure')""")
        c.execute("CREATE VIEW first_pair AS SELECT *, 'first-snapshot' version_id,NULL::TIMESTAMPTZ retrieved_at FROM fs")
        c.execute("INSERT INTO AEC_FinResAnn VALUES ('X','2020','2021-05-07','notice')")

    def event(self,code,name):
        self.c.execute("""INSERT INTO events VALUES ('X','2021-05-07','2020-12-31','2','A',
            'notice','matched_id',?,?,'correction')""",[code,name])

    def routes(self):
        statement_proofs(self.c)
        return self.c.sql('SELECT pub,amt,route FROM proposals').fetchall()

    def test_first_snapshot_and_itemized_unrelated_correction(self):
        self.event('B001101000','营业收入')
        self.assertEqual(self.routes(),[(date(2021,3,1),-5,'original_with_itemized_other_corrections')])

    def test_missing_breakdown_does_not_prove_unchanged(self):
        self.assertEqual(self.routes(),[])

    def test_single_ambiguous_item_or_competing_notice_blocks(self):
        self.event('B001101000','营业收入')
        self.event(None,'待核项目')
        self.assertEqual(self.routes(),[])

    def test_mislabeled_target_and_unlinked_later_date(self):
        self.event('B001101000','归属于母公司股东的净利润')
        self.c.execute("UPDATE fs SET declared='2021-05-07,2021-06-10'")
        self.assertEqual(self.routes(),[])


class ExportTests(unittest.TestCase):
    def test_repeat_preserves_bytes_with_different_aggregate_key_order(self):
        with TemporaryDirectory() as tmp, patch('quant_core.legacy_campaigns.ml_coverage_release.aggregate',return_value=(
                [],[dict(month='2025-10',factor='ep')])), patch('quant_core.legacy_campaigns.ml_coverage_release.verify') as check:
            check.side_effect=[dict(months=1,uses={'z':2,'a':1}),dict(uses={'a':1,'z':2},months=1),
                               dict(months=1,uses={'a':1,'z':3})]
            pins=dict(version='synthetic',panel={'sha256':'test'})
            folder=Path(tmp)
            export(None,pins,folder)
            before=(folder/'ml_coverage_v7_summary.json').read_bytes()
            export(None,pins,folder)
            with self.assertRaisesRegex(ValueError,'aggregate differs'):
                export(None,pins,folder)
            self.assertEqual((folder/'ml_coverage_v7_summary.json').read_bytes(),before)
