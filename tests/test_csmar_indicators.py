"""Synthetic CSMAR library fixtures. No supplier rows or financial outcomes."""
from datetime import date,datetime
from decimal import Decimal
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import duckdb

import test_csmar_financial as prior
from quant_core.csmar_financial import import_files,read
from quant_core.csmar_indicator_catalog import native_role,profile
from quant_core.csmar_indicator_library import IndicatorLibrary,Issuer,local_stamp
from quant_core.csmar_indicator_pit import Unavailable,actual_release,compute,dependencies
from quant_core.csmar_library_release import POLICY
from quant_core.csmar_library_store import import_wide,schema_key,verify_wide
from quant_core.lake import sha256

POL=read(POLICY)
SPECS={v['id'].split('.')[-1]:v for v in POL['candidates']}


def issuer():
    lib=SimpleNamespace(policy=POL,trusted={t:True for t in ['IAR_Rept','IAR_Forecdt','FS_Combas',
        'FS_Comins','FI_T1','FI_T9','AEC_FinErrCrrct','AEC_FinResAnn']},
        through=date(2024,12,31),official={})
    i=Issuer(lib,'issuer','012345.SZ',datetime(2020,1,1),datetime(2024,12,31))
    for p,day,profit in [('2022-03-31','2022-04-20','20'),('2022-12-31','2023-03-20','100'),
                        ('2023-03-31','2023-04-20','12')]:
        period=date.fromisoformat(p)
        src=dict(src_member='synthetic',src_start=12)
        i.data['IAR_Rept'][period]=[dict(**src,Reptyp='4' if period.month==12 else '1',Sctcd='2',Annodt=day)]
        i.data['IAR_Forecdt'][period]=[dict(**src,Sctcd='2',Actudt=day,Firforecdt='2020-01-01')]
        i.data['FI_T1'][period]=[dict(**src,Typrep='A',Source='0',F011201A='0.5')]
        i.data['FS_Combas'][period]=[dict(**src,Typrep='A',IfCorrect='0',DeclareDate=None,
            A003101000='100',A001000000='300',A002000000='150')]
        i.data['FS_Comins'][period]=[dict(**src,Typrep='A',IfCorrect='0',DeclareDate=None,B002000000=profit)]
        i.data['FI_T9'][period]=[dict(**src,Typrep='A',Source='0',F090101C='0.92')]
    i.index_dates()
    return i


def snapshot(i,spec,day):
    r={}
    i.feature(SPECS[spec],local_stamp(day+'T15:01:00+08:00'),r)
    return r


class IndicatorClocks(unittest.TestCase):
    def test_actual_day_plan_region_and_report_kind(self):
        p=date(2020,12,31)
        e=dict(src_member='x',src_start=3,Sctcd='2',Reptyp='4',Annodt='2021-03-12')
        s=dict(src_member='y',src_start=5,Sctcd='2',Actudt=None,Firforecdt='2021-02-01')
        self.assertIsNone(actual_release(p,'2',[],[s])[0])
        self.assertEqual(actual_release(p,'2',[e],[s])[:2],(date(2021,3,12),None))
        self.assertEqual(actual_release(p,'2',[e],[s|{'Actudt':'2021-03-13'}])[1],'actual_publication_conflict')
        self.assertIsNone(actual_release(p,'1',[e],[s])[0])
        self.assertIsNone(actual_release(p,'2',[e|{'Reptyp':'1'}],[])[0])
        self.assertEqual(actual_release(date(2021,1,1),'2',[e],[s])[1],'opening_or_nonquarter')
        self.assertIsNone(actual_release(p,'2',[e|{'Annodt':'2021-00-01'}],[])[0])

    def test_previous_year_revision_reaches_current_ttm_without_future_fill(self):
        i=issuer()
        before=snapshot(i,'F090101C','2023-05-20')
        p=date(2022,12,31)
        i.data['FS_Comins'][p][0].update(IfCorrect='1',DeclareDate='2023-06-01',B002000000='90')
        i.events[p]=[dict(state_role='A',ReportObject='2',AccountingSubjectCode='B002000000',
            AccountingSubject='净利润',CorrectionDescription='1',SubjectType='1',link_status='matched_id',
            amount_status='exact',original_notice_day=date(2023,3,20),event_day=date(2023,6,1),
            before_yuan='100',after_yuan='90',src_member='correction',src_start=4)]
        i.data['FI_T9'][date(2023,3,31)][0]['F090101C']='0.82'
        i.facts.clear()
        self.assertEqual(before['value'],snapshot(i,'F090101C','2023-05-20')['value'])
        on=snapshot(i,'F090101C','2023-06-01')
        following=snapshot(i,'F090101C','2023-06-02')
        self.assertEqual((on['value'],following['value']),(0.92,0.82))
        self.assertEqual((on['period'],following['period']),('2023-03-31','2023-03-31'))
        self.assertTrue(following['value_id'].endswith('.reconstructed.v1'))
        self.assertFalse(any(c['events'] for c in on['components']))
        self.assertEqual(following['last_public_day'],'2023-06-01')
        i.events[p].append(i.events[p][0]|dict(after_yuan='10'))
        i.facts.clear()
        with self.assertRaisesRegex(Unavailable,'same_day'):
            snapshot(i,'F090101C','2023-06-03')

    def test_source_ipo_variants_staleness_and_future_eligibility(self):
        i=issuer()
        self.assertEqual(snapshot(i,'F011201A','2023-04-20')['period'],'2022-12-31')
        self.assertEqual(snapshot(i,'F011201A','2023-04-21')['period'],'2023-03-31')
        with self.assertRaisesRegex(Unavailable,'latest_share_date'):
            snapshot(i,'F090102C','2023-04-21')
        with self.assertRaisesRegex(Unavailable,'stale'):
            snapshot(i,'F011201A','2023-12-01')
        with self.assertRaisesRegex(Unavailable,'outside_frozen'):
            snapshot(i,'F011201A','2019-12-01')
        p=date(2023,3,31)
        i.data['FI_T1'][p][0]['Source']='1'
        with self.assertRaisesRegex(Unavailable,'IPO_only'):
            snapshot(i,'F011201A','2023-04-21')
        i.data['FI_T1'][p][0]['Source']='0'
        i.data['FS_Combas'][p].append(dict(i.data['FS_Combas'][p][0],A001000000='10'))
        i.facts.clear()
        with self.assertRaisesRegex(Unavailable,'conflicting_statement'):
            snapshot(i,'F011201A','2023-04-21')

    def test_terminal_mismatch_and_official_later_restatement(self):
        i=issuer()
        p=date(2023,3,31)
        i.data['FI_T1'][p][0]['F011201A']='0.8'
        with self.assertRaisesRegex(Unavailable,'disagrees'):
            snapshot(i,'F011201A','2023-04-21')
        i.data['FI_T1'][p][0]['F011201A']='0.5'
        i.lib.official={'issuer/2023q1':[dict(role='restated_close',balance_date=str(p),day='2023-05-01',amount_cny='302')]}
        self.assertEqual(snapshot(i,'F011201A','2023-05-01')['value'],0.5)
        with self.assertRaisesRegex(Unavailable,'official_closing'):
            snapshot(i,'F011201A','2023-05-02')

    def test_future_null_ratio_keeps_original_value_if_chain_proves_it(self):
        i=issuer()
        p=date(2023,3,31)
        self.assertEqual(snapshot(i,'F011201A','2023-04-25')['value'],0.5)
        # Use a negative net-profit denominator. The native ratio becomes NULL after correction.
        i.lib.trusted['FI_T6']=True
        i.lib.trusted['FS_Comscfd']=True
        src=dict(src_member='fixture',src_start=1)
        i.data['FS_Comscfd'][p]=[dict(**src,Typrep='A',IfCorrect='0',DeclareDate=None,C001000000='6')]
        i.data['FI_T6'][p]=[dict(**src,Typrep='A',Source='0',F060101B='0.500000')]
        original=snapshot(i,'F060101B','2023-04-25')
        i.facts.clear()
        i.data['FI_T6'][p][0]['F060101B']=None
        i.data['FS_Comins'][p][0].update(B002000000='-2',IfCorrect='1',DeclareDate='2023-05-03')
        i.events[p]=[dict(state_role='A',ReportObject='2',AccountingSubjectCode='B002000000',
            AccountingSubject='净利润',CorrectionDescription='1',SubjectType='1',link_status='matched_id',
            amount_status='exact',original_notice_day=date(2023,4,20),event_day=date(2023,5,3),
            before_yuan='12',after_yuan='-2',src_member='change',src_start=12)]
        self.assertEqual(snapshot(i,'F060101B','2023-04-25')['value'],original['value'])
        with self.assertRaisesRegex(Unavailable,'negative_denominator'):
            snapshot(i,'F060101B','2023-05-04')

    def test_formula_versions_negative_profit_and_end_balance(self):
        q=date(2023,6,30)
        self.assertEqual(len(dependencies(SPECS['F050204C'],q)),5)
        self.assertEqual(len(dependencies(SPECS['F050204C'],date(2023,12,31))),3)
        self.assertEqual(compute(SPECS['F050204C'],q,list(map(Decimal,['22','70','12','110','90']))),Decimal('0.8'))
        self.assertEqual(compute(SPECS['F081603B'],q,[Decimal('2'),Decimal('-2')]),Decimal('2'))
        with self.assertRaises(Unavailable):
            compute(SPECS['F081002B'],q,[Decimal('2'),Decimal('-2')])

    def test_explicit_ids_preserve_duplicate_and_unknown_candidates(self):
        i=issuer()
        lib=object.__new__(IndicatorLibrary)
        lib.specs={s['id']:s for s in SPECS.values()}
        lib.policy=POL
        lib.release={'id':'synthetic'}
        lib.rules='rules'
        lib.pinned_acceptance=None
        lib.issuers=lambda *_:{'issuer':i}
        keys=[dict(security_id=s,decision_at='2023-05-20T15:01:00+08:00') for s in ('issuer','absent','issuer')]
        ids=[SPECS['F011201A']['id'],SPECS['F090102C']['id']]
        result=lib.features(keys,ids,purpose=POL['purpose'])
        self.assertEqual(len(result),6)
        self.assertEqual([r['value'] for r in result],[0.5,None,None,None,0.5,None])
        with self.assertRaises(ValueError):
            lib.features(keys,['csmar.FI_T10.F100103C'],purpose=POL['purpose'])
        with self.assertRaises(ValueError):
            lib.features(keys,ids,purpose='live')


class WideImportTests(unittest.TestCase):
    def test_incremental_archive_duplicate_shard_hold_and_old_release(self):
        baseline=prior.ReleaseTests()
        baseline.setUp()
        self.addCleanup(baseline.doCleanups)
        settings=baseline.settings
        legacy,_=import_files(settings,baseline.input,baseline.docs)
        old_hash=sha256(legacy)
        new=baseline.root/'today'
        new.mkdir()
        h=['Stkcd','Accper','Source','F090101C','F090102C']
        record=dict(Stkcd='012345',Accper='2021-12-31',Source='0',F090101C='0',F090102C='')
        prior.fixture_zip(new,'FI_T9',h,[record])
        shutil.copyfile(new/'FI_T9.zip',new/'copy.zip')
        scope=read(legacy)['dependencies']['identity_scope']
        with patch('quant_core.csmar_library_store.scope_reference',return_value=scope):
            first,reused=import_wide(settings,[new],baseline.docs,legacy_path=legacy)
            self.assertFalse(reused)
            v=read(first)
            self.assertEqual(len(v['parts']['FI_T9']),1)
            self.assertEqual(sum(m['state']=='duplicate_content' for m in v['members']),1)
            aliases=[r['path'] for name,r in v['archived'].items() if name.endswith(('/copy.zip','/FI_T9.zip'))]
            self.assertEqual(len(set(aliases)),1)
            first_hash=sha256(first)
            self.assertTrue(import_wide(settings,[new],baseline.docs,base=first,legacy_path=legacy)[1])
            (new/'copy.zip').unlink()
            (new/'FI_T9.zip').unlink()
            prior.fixture_zip(new,'FI_T9',h,[record|{'F090101C':'7'}])
            with zipfile.ZipFile(new/'bad.zip','w') as f:
                f.writestr('broken.csv','Stkcd,Missing\\n012345,0')
            (new/'damaged.zip').write_bytes(b'not-a-zip')
            second,_=import_wide(settings,[new],baseline.docs,base=first,legacy_path=legacy)
            v=read(second)
            self.assertEqual(len(v['parts']['FI_T9']),2)
            self.assertEqual(v['status'],'partial')
            self.assertEqual({r['table'] for r in v['failed']},{'broken',None})
            verify_wide(settings,v)
            paths=[str(settings.warehouse/p['parquet']['path']) for p in v['parts']['FI_T9'].values()]
            with duckdb.connect() as con:
                con.read_parquet(paths).create_view('FI_T9')
                stats=profile(con,'FI_T9',h)
                self.assertEqual(stats['grain']['conflicting_groups'],1)
                self.assertEqual(stats['fields']['F090102C']['missing'],2)
                self.assertEqual(con.execute('select distinct Stkcd from FI_T9').fetchone()[0],'012345')
            self.assertEqual(sha256(first),first_hash)
            self.assertEqual(sha256(legacy),old_hash)

    def test_key_and_non_feature_roles(self):
        self.assertIn('SubjectCode',schema_key('FN_FN046',[]))
        self.assertNotIn('Typrep',schema_key('FI_T2',['Stkcd','Accper','Indcd']))
        self.assertIn('Reptyp',schema_key('IAR_Rept',[]))
        self.assertEqual(native_role('FI_T10','Indcd'),'metadata')
        self.assertEqual(native_role('FI_T9','F090102C'),'supplier_indicator')
