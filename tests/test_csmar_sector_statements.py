"""Synthetic statement templates, version clocks and denominator-preserving joins."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.csmar_financial import import_files, read
from quant_core.csmar_indicator_catalog import profile
from quant_core.csmar_indicator_library import local_stamp
from quant_core.csmar_indicator_pit import Unavailable
from quant_core.csmar_library_store import import_wide, is_sector_statement, schema_key
from quant_core.csmar_sector_release import aligned, register_base, register_panel
from quant_core.csmar_sector_statements import (COLUMNS, PROJECT_IDS, PROTOCOL, QUARTERS, SectorHistory, amount_digest,
                                                revision_value, scope_for, validate_window, visible_main)
from quant_core.lake import parquet_new, sha256
import test_csmar_financial as prior
from test_csmar_indicators import issuer


def at(day):
    return local_stamp(str(day)+'T00:00:00+08:00')


def fixture():
    book = SectorHistory.__new__(SectorHistory)
    book.policy = read(PROTOCOL)
    book.policy['comparative_holds'] = []
    book.policy['revenue_controls'] = {}
    company = issuer()
    company.lib.policy = dict(company.lib.policy,first_period='2020-01-01',tolerance='0.00000051')
    company.lib.trusted.update(FS_Comscfd=True)
    book.lib = company.lib
    book.kinds,book.facts,book.anchors = defaultdict(set),defaultdict(list),defaultdict(list)
    book.indirect = defaultdict(list)
    book.comparators = {}
    for p in company.public:
        key = '012345',p
        book.kinds[key].add('bank')
        for term,(role,code,_,_) in book.policy['terms'].items():
            table = 'FS_Com'+role
            if table=='FS_Comscfd':
                company.data[table][p]=[dict(Typrep='A',IfCorrect='0',DeclareDate=None,src_member='direct',
                                             src_start=33,C001000000='18')]
            base = company.data[table][p][0]
            if term=='reported_revenue':
                base[code] = '100' if p.year==2022 else '115'
                book.anchors[key].append(base)
            book.facts[key,'bank',term].append(dict(base,InstitutionID='entity',src_member='specialist'))
    return book,company


class SectorInputs(unittest.TestCase):
    def test_sector_zip_idempotently_extends_old_release(self):
        base = prior.ReleaseTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        legacy,_ = import_files(base.settings,base.input,base.docs)
        old_hash = sha256(legacy)
        folder = base.root/'supplement'
        folder.mkdir()
        h = ['Stkcd','EndDate','Typrep','InstitutionID','B001100000']
        prior.fixture_zip(folder,'FS_BComins',h,[dict(zip(h,['012345',d,s,'x','123']))
                           for d,s in [('2023-03-31','A'),('2023-06-30','A'),('2023-06-30','B')]])
        with patch('quant_core.csmar_library_store.scope_reference',return_value=read(legacy)['dependencies']['identity_scope']):
            path,used = import_wide(base.settings,[folder],base.docs,legacy_path=legacy)
            self.assertFalse(used)
            self.assertEqual(import_wide(base.settings,[folder],base.docs,base=path,legacy_path=legacy),(path,True))
        part = next(iter(read(path)['parts']['FS_BComins'].values()))
        self.assertEqual(part['metadata']['logical_records'],3)
        self.assertEqual(len(part['rejected']),0)
        self.assertEqual(sha256(legacy),old_hash)

    def test_native_grain_includes_quarter_and_scope(self):
        table='FS_Dcombas'
        self.assertTrue(is_sector_statement(table))
        self.assertFalse(is_sector_statement('FS_Combas'))
        header=['Stkcd','EndDate','Typrep','A001000000']
        with duckdb.connect() as c:
            c.execute("CREATE TABLE FS_Dcombas(Stkcd VARCHAR,EndDate VARCHAR,Typrep VARCHAR,A001000000 VARCHAR)")
            c.executemany("INSERT INTO FS_Dcombas VALUES ('123456',?,?,?)",
                [('2023-01-01','A','12'),('2023-03-31','A','13'),('2023-06-30','A','14'),('2023-06-30','B','8')])
            self.assertEqual(schema_key(table,header),header[:3])
            self.assertEqual(profile(c,table,header)['grain']['duplicate_key_groups'],0)
            c.execute("INSERT INTO FS_Dcombas VALUES ('123456','2023-06-30','A','15')")
            self.assertEqual(profile(c,table,header)['grain']['conflicting_groups'],1)
        self.assertNotIn((1,1),QUARTERS)
        self.assertEqual(scope_for({'bank','broker'}),'ambiguous')

    def test_window_conflict_and_unknown_never_pass_for_same_name(self):
        r=dict(IfCorrect='0',DeclareDate=None,value='100.00')
        validate_window(r,r|{'value':'100'},'value')
        for anchor in [None,r|{'value':'99'},r|{'value':None},r|{'DeclareDate':'2026-11-04'}]:
            with self.assertRaises(Unavailable):
                validate_window(r,anchor,'value')
        with self.assertRaises(Unavailable):
            validate_window(r|{'value':None},r|{'value':None},'value')

    def test_scoped_field_clocks_direct_cash_and_duplicate(self):
        b,i=fixture()
        p=date(2023,3,31)
        get=lambda when: b.term(i,'012345','bank','ocf',p,at(when))
        with self.assertRaisesRegex(Unavailable,'not_yet_disclosed'):
            get('2023-04-20')
        actual=get('2023-04-21')
        self.assertEqual((actual['table'],actual['field'],actual['basis'],actual['value']),
                         ('FS_BComscfd','C001000000','ytd_direct',Decimal(18)))
        self.assertEqual(actual['source_member'],'specialist')
        self.assertEqual(actual['old_window_anchor']['member'],'direct')
        b.indirect[('012345',p),'bank','entity']=[{'D000100000':'22'}]
        with self.assertRaisesRegex(Unavailable,'direct_indirect_disagree'):
            get('2023-04-22')
        b.indirect.clear()
        row=b.facts[('012345',p),'bank','ocf'][0]
        row['DeclareDate']='2026-11-02'
        with self.assertRaisesRegex(Unavailable,'window_revision_flags'):
            get('2023-05-01')
        b.facts[('012345',p),'bank','ocf'].append(dict(row))
        with self.assertRaisesRegex(Unavailable,'conflicting_sector'):
            get('2023-05-01')

    def test_age_of_latest_period_only_no_fallback(self):
        b,i=fixture()
        p=date(2023,3,31)
        self.assertEqual(visible_main(i,at('2023-04-20'),b.policy),date(2022,12,31))
        self.assertEqual(visible_main(i,at(p+timedelta(days=250)),b.policy),p)
        with self.assertRaisesRegex(Unavailable,'stale_report'):
            visible_main(i,at(p+timedelta(days=251)),b.policy)
        b.facts[('012345',p),'bank','liabilities'].clear()
        with self.assertRaisesRegex(Unavailable,'missing_sector_statement_row'):
            b.term(i,'012345','bank','liabilities',visible_main(i,at('2023-05-01'),b.policy),at('2023-05-01'))
        self.assertEqual(b.term(i,'012345','bank','assets',date(2022,3,31),at('2023-05-01'))['value'],300)

    def test_comparative_proof_has_own_clock_and_its_own_id(self):
        b,i=fixture()
        p=date(2023,3,31)
        spec=dict(id='csmar.FI_T8.F081603B',terms=['revenue'],formula='growth_yoy_abs',denominator='nonzero')
        vals=[Decimal(115),Decimal(100)]
        b.policy['revenue_controls'][i.security]=dict(period=str(p),template='bank',day='2023-04-23',
                pair_sha256=amount_digest(vals),cell_sha256=[amount_digest([x]) for x in vals],pdf_sha256='fixture',page=3)
        get=lambda d:b.formula(i,'012345','bank',spec,p,at(d))
        self.assertIsNone(get('2023-04-23')['value'])
        v=get('2023-04-24')
        self.assertEqual((v['id'],v['value']),(PROJECT_IDS['F081603B'],0.15))
        self.assertEqual(aligned('F081603B',None,'native_missing_despite_computable_inputs',v),('inherit',None))
        b.kinds['012345',date(2022,3,31)]={'insurance'}
        self.assertIn('template',get('2023-04-24')['status'])
        b.kinds['012345',date(2022,3,31)]={'bank'}
        b.facts[('012345',date(2022,3,31)),'bank','reported_revenue'][0]['InstitutionID']='different'
        self.assertIn('entity',get('2023-04-24')['status'])

    def test_ttm_reported_comparative_and_negative_profit(self):
        b,i=fixture()
        p=date(2023,3,31)
        vals=[Decimal(x) for x in ('12','100','20','300','300')]
        result=(vals[0]+vals[1]-vals[2])/300
        i.data['FI_T5'][p]=[dict(Source='0',Typrep='A',F050204C=str(result),src_member='ttm',src_start=0)]
        row=dict(F080603A='0',F081004B='-0.4',src_member='growth',src_start=2)
        b.comparators['012345',p]=[row]
        self.assertEqual(b.ttm_comparability(i,'012345',p,vals,result)['type'],'supplier_arithmetic')
        row['F081004B']='-0.3'
        with self.assertRaisesRegex(Unavailable,'basis_disagrees'):
            b.ttm_comparability(i,'012345',p,vals,result)
        spec=dict(id='csmar.FI_T6.F060101B',terms=['ocf','profit'],formula='ratio',denominator='positive')
        b.facts[('012345',p),'bank','profit'][0]['B002000000']='-10'
        i.data['FS_Comins'][p][0]['B002000000']='-10'
        blocked=b.formula(i,'012345','bank',spec,p,at('2023-05-01'))
        self.assertIn('negative_denominator',blocked['status'])
        self.assertEqual(aligned('F060101B',None,'zero_or_disallowed_negative_denominator',blocked),('inherit',None))

    def test_scoped_official_restatement_and_preservation(self):
        cells=[dict(day=d,amount_cny=v,physical_page=3,numeric_column_one_based=1,sha256=h)
               for d,v,h in [('2023-04-01','10','first'),('2024-04-03','12','second')]]
        base=dict(value=Decimal(10))
        with self.assertRaisesRegex(Unavailable,'not_yet'):
            revision_value(base,cells,at('2023-04-01'))
        self.assertEqual(revision_value(base,cells,at('2024-04-03'))['value'],10)
        self.assertEqual(revision_value(base,cells,at('2024-04-04'))['value'],12)
        self.assertEqual(base['value'],10)
        p=dict(value=1.2,status='same_report_supplier_supported',evidence=None)
        self.assertEqual(aligned('F011201A',None,'native_missing_despite_computable_inputs',p),('project_recovery',1.2))
        self.assertEqual(aligned('F011201A',None,'revision_coverage_unknown',p),('inherit',None))
        self.assertEqual(aligned('F011201A',1.1,'native',p),('inherit',1.1))
        p.update(evidence='pdf',status='dated_filing_components')
        self.assertEqual(aligned('F011201A',1.1,'native',p),('official_value_change',1.2))

    def test_sparse_left_join_preserves_unknown_and_nonfinancial_keys(self):
        with tempfile.TemporaryDirectory() as tmp, duckdb.connect() as con:
            folder=Path(tmp)
            d=date(2023,4,5)
            p=date(2022,12,31)
            common=dict(trade_date=d,report_period=p,state_day=d,first_disclosure=date(2023,4,1),
                        F011201A_status='valid',**{c:1.0 for c in COLUMNS})
            data=[dict(common,security_id=s,stock_code=s) for s in ['firm','bank','unknown']]
            parquet_new(pd.DataFrame(data),folder/'base.parquet')
            classes=[dict(security_id=s,stock_code=s,period=p,kind=k) for s,k in [('firm','general_only'),('bank','bank')]]
            parquet_new(pd.DataFrame(classes),folder/'classes.parquet')
            calendar=pd.DataFrame([dict(security_id='bank',starts=d)])
            register_base(con,{'x':str(folder/'base.parquet')},folder/'classes.parquet',calendar)
            state=dict(security_id='bank',state_day=d,epoch=d,revised_term_visible=False,revised_dependency=False)
            for col in COLUMNS:
                state.update({col+'_action':'inherit',col+'_override':None,col+'_project':None,col+'_project_status':'missing'})
            state['F011201A_action']='official_conflict_exit'
            parquet_new(pd.DataFrame([state]),folder/'states.parquet')
            register_panel(con,folder/'states.parquet')
            actual=con.sql('SELECT security_id,kind,new_F011201A FROM sector_panel ORDER BY 1').fetchall()
            self.assertEqual(actual,[('bank','bank',None),('firm','general_only',1.0),('unknown','unknown',1.0)])
