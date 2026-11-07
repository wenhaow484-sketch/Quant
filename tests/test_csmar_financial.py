"""Synthetic exports only. Dates and monetary amounts are invented."""
import csv
from datetime import date
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import duckdb

from quant_core.config import Settings
from quant_core.csmar_financial import check, import_files
from quant_core.csmar_pit import reconstruct
from quant_core.csmar_query import query_asof
from quant_core.csmar_source import ANN, COMMON, DETAIL, HEADERS, csv_records, inventory
from quant_core.csmar_verify import reconcile_bytes
from quant_core.lake import sha256
from quant_core.market_month import file_reference


def fixture_zip(folder, table, header, rows):
    body = io.StringIO(newline='')
    writer = csv.writer(body,quoting=csv.QUOTE_ALL)
    writer.writerow(header)
    for row in rows:
        writer.writerow([row.get(c,'') for c in header])
    csv_bytes = body.getvalue().encode('utf-8-sig')
    des = '\n'.join(c+' [synthetic] - fixture' for c in header).encode()
    with zipfile.ZipFile(folder/(table+'.zip'),'w') as z:
        z.writestr(table+'.csv',csv_bytes)
        z.writestr(table+'[DES][csv].txt',des)
    return hashlib.sha256(csv_bytes).hexdigest(), hashlib.sha256(des).hexdigest()


class CsvTests(unittest.TestCase):
    def test_quotes_newlines_bad_width_and_unclosed_recovery(self):
        header = HEADERS[DETAIL].split()
        row = dict(Symbol='012345',DeclareDate='2020-02-01',AnnouncementID='0001234567890123456789',
                   AccountPolicyChgName='paragraph, first\nsecond',AmmoutAfter='0.0000')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fixture_zip(folder,DETAIL,header,[row])
            with zipfile.ZipFile(folder/(DETAIL+'.zip')) as z:
                data = z.read(DETAIL+'.csv')
            header_bytes, complete = data.split(b'\r\n',1)
            broken = complete.replace(b'paragraph, first\nsecond',b'prose "bare" quote')
            invalid = complete.replace(b'0.0000',b'9"0')
            path = folder/'unit.csv'
            path.write_bytes(header_bytes+b'\r\n'+complete+broken+invalid+b'"012346","x"\r\n'+complete)
            records = list(csv_records(path,DETAIL,'utf-8-sig'))[1:]
            self.assertEqual([r[0][-1] for r in records],['standard','recovered_text_quote','unclosed_record',
                                                         'wrong_column_or_record_count','standard'])
            self.assertEqual(records[0][1][0],'012345')
            self.assertEqual(records[1][1][-1],'prose "bare" quote')
            self.assertEqual(records[0][1][8],'0001234567890123456789')
            self.assertEqual(records[0][1][17],'')
            self.assertEqual(records[0][1][19],'0.0000')
            self.assertEqual(records[-1][0][1],path.stat().st_size)
            self.assertTrue(all(a[0][1]==b[0][0] for a,b in zip(records,records[1:])))

    def test_unsafe_zip_never_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with zipfile.ZipFile(root/'unsafe.zip','w') as z:
                z.writestr('../alien.txt','not an export')
            with self.assertRaises(ValueError):
                inventory(root,root)


class ChainTests(unittest.TestCase):
    def test_ipo_first_public_day_and_missing_event_authority(self):
        kw=dict(period=date(2019,12,31),first_day=date(2023,6,1),latest='0',changes=[],
                amount_basis='comparable_closing_or_ytd',supplier_no_change=True)
        self.assertEqual(reconstruct(**kw,at='2021-08-10T15:01+08:00')['reasons'],['before_first_disclosure'])
        self.assertEqual(reconstruct(**kw,at='2023-06-02T00:00+08:00')['value'],'0')
        self.assertEqual(reconstruct(**(kw|dict(supplier_no_change=False)),at='2023-06-02T00:00+08:00')['reasons'],
                         ['revision_coverage_unknown'])
        self.assertIsNone(reconstruct(**(kw|dict(first_day=None)),at='2023-06-02T00:00+08:00')['value'])

    def test_original_two_revisions_and_append(self):
        first=date(2024,4,1)
        changes=[dict(day=date(2024,5,6),before='100',after='105',compatible=True),
                 dict(day=date(2024,6,7),before='105',after='91',compatible=True)]
        def query(at, events, final):
            return reconstruct(period=date(2023,12,31),at=at,latest=final,first_day=first,
                changes=events,amount_basis='comparable_closing_or_ytd',supplier_no_change=True)
        self.assertEqual(query('2024-04-01T15:01+08:00',changes,'91')['reasons'],['before_first_disclosure'])
        for at,expected in [('2024-05-06T15:01+08:00','100'),('2024-05-07T00:00+08:00','105')]:
            self.assertEqual(query(at,changes[:1],'105')['value'],expected)
            self.assertEqual(query(at,changes,'91')['value'],expected)
        self.assertEqual(query('2024-06-08T00:00+08:00',changes,'91')['value'],'91')
        for updated in [[*changes,changes[-1]], [changes[0],changes[1]|{'before':'13'}],
                        [changes[0]|{'before':None}], [changes[0]|{'compatible':False}]]:
            self.assertIsNone(query('2025-01-01T00:00+08:00',updated,'91')['value'])


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.input=self.root/'input'
        self.docs=self.root/'docs'
        self.input.mkdir()
        self.docs.mkdir()
        proof=self.docs/'basis.txt'
        proof.write_text('synthetic scope for standard consolidated CNY factories',encoding='utf8')
        wh=self.root/'warehouse'
        wh.mkdir()
        self.settings=Settings(self.root/'config',self.root,wh,*(wh/k for k in
            ('raw','core','mart','state','reports','catalog.duckdb')),'')
        identity=wh/'scope.parquet'
        with duckdb.connect() as con:
            con.execute("COPY (SELECT '012345.SZ' stock_code, 'issuer-one' security_id) TO ? (FORMAT PARQUET)",
                        [str(identity)])
        mock=patch('quant_core.csmar_financial.scope_reference',return_value=file_reference(self.settings,identity))
        mock.start()
        self.addCleanup(mock.stop)
        self.report=dict(Symbol='012345',DeclareDate='2021-05-10',Accper='2020',
                         AnnouncementID='00012345678901234567890',Title='precise title')
        self.detail=dict(Symbol='012345',DeclareDate='2021-05-10',CorrectionYear='2020',
                CorrectionAccouPeri='2020-12-31',ReportObject='1',StateTypeCode='A',Title='precise title',
                AnnouncementID=self.report['AnnouncementID'],AccountingSubjectCode='A001000000',
                AccountingSubject='资产总计',SubjectType='2',CorrectionDescription='1',ReportType='年报',
                ChgNum='1',AmmoutBefore='90.0000',AdjustmentAmount='10.0000',AmmoutAfter='100.0000',
                MisrepDisclosureDate='2021-04-02')
        fixture_zip(self.input,ANN,HEADERS[ANN].split(),[self.report])
        fixture_zip(self.input,DETAIL,HEADERS[DETAIL].split(),[self.detail,self.detail|{'StateTypeCode':'c',
            'AmmoutBefore':'', 'AmmoutAfter':'','AnnouncementID':''},self.detail|{'StateTypeCode':'D'},
            self.detail|{'StateTypeCode':'B','AnnouncementID':'other'}])
        self.proof_hash=sha256(proof)

    def test_quarantine_survives_release_and_financial_specialist_cannot_fill_main(self):
        original=self.input/(DETAIL+'.zip')
        with zipfile.ZipFile(original) as z:
            entries={name:z.read(name) for name in z.namelist()}
        entries[DETAIL+'.csv']+=b'"012345","2021-05-10","incomplete"\r\n'
        with zipfile.ZipFile(original,'w') as z:
            for name,raw in entries.items():
                z.writestr(name,raw)
        fixture_zip(self.input,'FS_BCombas',(*COMMON,'A001000000'),
            [dict(Stkcd='012345',Accper='2020-12-31',Typrep='A',A001000000='9')])
        p,_=import_files(self.settings,self.input,self.docs)
        m,q=check(self.settings,p)
        self.assertIn('FS_BCombas',q['unmapped_tables'])
        self.assertIn('FS_Combas',q['missing'])
        self.assertNotIn('latest_corrected',m['derived'])
        self.assertEqual(q['csv'][DETAIL][0]['logical_records'],5)
        self.assertEqual(reconcile_bytes(self.settings,m,q)[DETAIL],dict(compared_rows=4,compared_cells=84,quarantined=1))

    def test_real_entrypoints_missing_inputs_and_protection(self):
        # Interrupt after parsing both files. No half-published manifest may be reused.
        with patch('quant_core.csmar_financial.event_view',side_effect=RuntimeError('fixture interruption')):
            with self.assertRaisesRegex(RuntimeError,'fixture interruption'):
                import_files(self.settings,self.input,self.docs)
        self.assertEqual(list(self.settings.reports.rglob('manifest.json')),[])
        raw_before={p:sha256(p) for p in self.settings.raw.rglob('*') if p.is_file()}
        path,reused=import_files(self.settings,self.input,self.docs)
        self.assertFalse(reused)
        self.assertEqual(raw_before,{p:sha256(p) for p in self.settings.raw.rglob('*') if p.is_file()})
        manifest,quality=check(self.settings,path)
        self.assertEqual(manifest['dependencies']['source']['declared_export'],
                         dict(exported_at=None,query_conditions=None))
        audit=quality['events']
        self.assertEqual(reconcile_bytes(self.settings,manifest,quality)[DETAIL]['compared_cells'],84)
        self.assertEqual(audit['rows'],4)
        self.assertEqual(audit['column_role'],{'closing':2,'opening':2})
        self.assertEqual(audit['link_status'],{'matched_id':2,'matched_composite':1,'different_ids':1})
        self.assertEqual(audit['issues']['adjustment_only'],1)
        result=query_asof(self.settings,path,'012345.SZ',date(2020,12,31),'total_assets','2021-04-03T15:01+08:00')
        self.assertIn('missing_FS_Combas',result['reasons'])
        self.assertEqual(result['visible_correction_evidence'],[])
        self.assertEqual(import_files(self.settings,self.input,self.docs),(path,True))
        saved=sha256(path)
        fixture_zip(self.input,ANN,HEADERS[ANN].split(),[self.report,self.report])
        newer,_=import_files(self.settings,self.input,self.docs)
        self.assertNotEqual(newer,path)
        self.assertEqual(check(self.settings,newer)[1]['events']['link_status']['ambiguous_id'],2)
        self.assertEqual(sha256(path),saved)
        check(self.settings,path)
        core=self.settings.warehouse/manifest['tables'][DETAIL][0]['path']
        core.write_bytes(b'damaged synthetic file')
        with self.assertRaises(ValueError):
            check(self.settings,path)

    def test_later_files_actual_date_and_balances(self):
        base=dict(Stkcd='012345',Accper='2020-12-31',Typrep='A',IfCorrect='yes',DeclareDate='2021-05-10',
                  A001000000='100.0000')
        digest,_=fixture_zip(self.input,'FS_Combas',(*COMMON,'A001000000'),[base,
            base|{'Accper':'2021-01-01','A001000000':'500.0'},base|{'Typrep':'B','A001000000':'720'}])
        # Native column names are deliberately synthetic. A receipt must bind the mapping to the exact DES.
        _,dictionary=fixture_zip(self.input,'DemoDates',['Issuer','ReportEnd','Actual','Kind'],
            [dict(Issuer='012345',ReportEnd='2020-12-31',Actual='2021-04-02',Kind='original'),
             dict(Issuer='012345',ReportEnd='2021-01-01',Actual='2021-04-02',Kind='original')])
        mapping=dict(table='DemoDates',symbol='Issuer',period='ReportEnd',actual_first_date='Actual',
                     des_sha256=dictionary,filters={'Kind':'original'},statement_evidence={'FS_Combas':dict(
                         csv_sha256=[digest],security_ids=['issuer-one'],basis='closing',currency='CNY',
                         evidence_sha256=self.proof_hash)})
        with self.assertRaises(ValueError):
            import_files(self.settings,self.input,self.docs,mapping|{'des_sha256':'0'*64})
        path,_=import_files(self.settings,self.input,self.docs,mapping)
        def get(period,at):
            return query_asof(self.settings,path,'issuer-one',date.fromisoformat(period),'total_assets',at)
        self.assertEqual(get('2020-12-31','2020-12-31T15:01+08:00')['reasons'],['before_first_disclosure'])
        self.assertEqual(get('2020-12-31','2021-05-10T15:01+08:00')['value'],'90.0000')
        self.assertEqual(get('2020-12-31','2021-05-11T00:00+08:00')['value'],'100.0000')
        self.assertEqual(get('2021-01-01','2021-05-11T00:00+08:00')['reasons'],['opening_or_unknown_period'])
        mapping['statement_evidence']['FS_Combas']['currency']='unknown'
        held,_=import_files(self.settings,self.input,self.docs,mapping)
        status=query_asof(self.settings,held,'issuer-one',date(2020,12,31),'total_assets','2021-06-01T15:01+08:00')
        self.assertEqual(status['reasons'],['unverified_statement_basis'])
