"""Independent byte-for-byte locator and field reconciliation against the archived CSV."""
import csv
import io
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

from .csmar_source import TEXT_QUOTES
from .bulk_month import fingerprint
from .config import PROJECT_ROOT, within_root
from .csmar_financial import read
from .csmar_pit import reconstruct
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


def source_fields(data, codec, columns, table, recovered):
    text = data.decode(codec)
    if recovered:
        text = text.removesuffix('\n').removesuffix('\r')
        if not text.startswith('"') or not text.endswith('"'):
            raise ValueError('recovered source lacks outer quoted cells')
        cells = text[1:-1].split('","')
        if len(cells) != len(columns):
            raise ValueError('ambiguous original delimiters')
        # Repair isolated literal quotes in authorized text, then let the standard
        # CSV decoder independently decode all columns, including escaped commas.
        for i,col in enumerate(columns):
            if col in TEXT_QUOTES[table]:
                cells[i] = re.sub(r'(?<!")"(?!")','""',cells[i])
        text = '"'+ '","'.join(cells) +'"'
    rows=list(csv.reader(io.StringIO(text,newline=''),strict=True))
    if len(rows)!=1 or len(rows[0])!=len(columns):
        raise ValueError('source row width or quoting differs')
    return tuple(value or None for value in rows[0])


def reconcile_bytes(settings, manifest, quality):
    reader=FrozenReader(settings)
    rejects=reader.json(manifest['rejects'])
    counters={}
    with duckdb.connect() as con:
        for table, parts in manifest['tables'].items():
            counters[table]=dict(compared_rows=0,compared_cells=0,quarantined=0)
            for part, meta in zip(parts,quality['csv'][table],strict=True):
                digest=meta['member_sha256']
                archived=next(ref for ref in manifest['archived'].values() if ref['sha256']==digest)
                columns=meta['header']
                native=', '.join('"'+c+'"' for c in columns)
                query=con.execute(f'SELECT src_start,src_end,src_parse,{native} FROM read_parquet(?) ORDER BY src_start',
                                  [str(reader.file(part))])
                bad={r['start']:r for r in rejects if r['member']==digest}
                with reader.file(archived).open('rb') as f:
                    original_header=next(csv.reader([f.readline().decode(meta['encoding'])],strict=True))
                    if original_header!=columns:
                        raise ValueError('original CSV header differs')
                    def skip_rejected():
                        while f.tell() in bad:
                            record=bad.pop(f.tell())
                            n=record['end']-record['start']
                            if n<=0 or len(f.read(n))!=n:
                                raise ValueError('invalid quarantine locator')
                            counters[table]['quarantined']+=1
                    while batch:=query.fetchmany(4096):
                        for start,end,status,*row in batch:
                            skip_rejected()
                            if f.tell()!=start or end<=start:
                                raise ValueError('source records skipped or duplicated')
                            data=f.read(end-start)
                            fields=source_fields(data,meta['encoding'],columns,table,status=='recovered_text_quote')
                            if fields!=tuple(row):
                                raise ValueError(f'{table}: original fields disagree at offset {start}')
                            counters[table]['compared_rows']+=1
                            counters[table]['compared_cells']+=len(row)
                    skip_rejected()
                    if bad or f.read(1) or f.tell()!=meta['byte_end']:
                        raise ValueError('unaccounted end of source file')
    return counters


def stress_checks(con, locators):
    out={}
    for label,location in locators.items():
        if not location:
            out[label]={'status':'no_candidate'}
            continue
        row=con.execute("""SELECT Symbol,CorrectionAccouPeri,ReportObject,state_role,AccountingSubjectCode,
            original_notice_day,column_role,CorrectionDescription,amount_status
            FROM e WHERE src_member=? AND src_start=?""",location).fetchone()
        if row is None:
            raise ValueError('preselected event locator missing')
        item=dict(member=location[0],offset=location[1],field_role=row[6],source_cause=row[7],
                  amount_check=row[8],has_original_notice_day=row[5] is not None)
        if label=='multiple_corrections':
            chain=con.execute("""SELECT event_day,before_yuan,after_yuan FROM e WHERE Symbol=?
                AND CorrectionAccouPeri=? AND ReportObject=? AND state_role=? AND AccountingSubjectCode=?
                ORDER BY event_day,src_member,src_start""",row[:5]).fetchall()
            days={c[0] for c in chain}
            item.update(rows=len(chain),distinct_days=len(days),same_day_multiplicity=len(days)!=len(chain))
            if len(days)==len(chain) and None not in days:
                item['adjacent_pairs']=len(chain)-1
                item['matching_adjacent_amounts']=sum(a[2] is not None and a[2]==b[1] for a,b in zip(chain,chain[1:]))
        out[label]=item
    return out


def evidence_checks(settings, manifest, quality):
    """Cross-check a preselected correction against independently extracted original filing cells."""
    if 'events' not in manifest['derived']:
        return {'status':'missing_event_tables'}
    reader=FrozenReader(settings)
    source=read(PROJECT_ROOT/'config/financial_release_v3.json')['audited_filing_cells']
    available=within_root(settings.warehouse,source['path']).is_file()
    cells=reader.json(source)['original_cells'] if available else []
    original=[c for c in cells if (c['symbol'],c['quarter'],c['field'])==('300697.SZ','2025q3','total_assets')]
    original.sort(key=lambda c:c['day'])
    with duckdb.connect() as con:
        con.read_parquet(str(reader.file(manifest['derived']['events']))).create_view('e')
        con.read_parquet([str(reader.file(r)) for r in manifest['tables']['AEC_FinResAnn']]).create_view('a')
        found=con.execute("""SELECT original_notice_day,event_day,before_yuan,after_yuan,src_member,src_start
            FROM e WHERE security_id='300697.SZ' AND stated_period='2025-09-30'
            AND state_role='A' AND mapped_field='total_assets' AND amount_status='exact'
            AND link_status IN ('matched_id','matched_composite') AND CorrectionDescription='1'""").fetchall()
        problems=con.execute("""SELECT count(*) FILTER (WHERE abs(residual_yuan)>0.01 AND
                after_yuan-before_yuan=-adjustment_yuan), count(*) FILTER (WHERE abs(residual_yuan)>0.01
                AND before_yuan=after_yuan), count(*) FILTER (WHERE ann_locator IS NULL AND event_day <
                (SELECT min(try_cast(DeclareDate AS DATE)) FROM a)), count(*) FILTER (
                WHERE stated_period>event_day AND CorrectionDescription='3') FROM e""").fetchone()
        stress=stress_checks(con,quality['events']['stress_locators'])
    out=dict(official_cell_receipt=source if available else None, opposite_adjustment_sign=problems[0],
             unchanged_endpoints_nonzero_adjustment=problems[1], unlinked_before_notice_archive=problems[2],
             later_period_estimate_change=problems[3], preselected_stress=stress,
             comparison_case='300697.SZ/2025-09-30/total_assets',source='official_cells_and_csmar_event_only',
             latest_FS_reconciled=False)
    if len(original)!=2 or len(found)!=1:
        return out | {'status':'insufficient_evidence'}
    before_day,after_day,before,after,member,pos=found[0]
    if [(str(before_day),before),(str(after_day),after)]!=[(c['day'],Decimal(c['amount_cny'])) for c in original]:
        return out | {'status':'date_or_amount_mismatch'}
    out.update(status='two_filing_cells_and_event_match',member=member,offset=pos,
               filing_cells=original,boundaries={})
    # The terminal anchor in this bounded check is the corrected official filing, not an absent FS export.
    changes=[dict(day=after_day,before=before,after=after,compatible=True)]
    for at,expected in [('2025-10-21T15:01:00+08:00',None),('2025-10-22T00:00:00+08:00',before),
                        ('2025-11-20T15:01:00+08:00',before),('2025-11-21T00:00:00+08:00',after)]:
        observed=reconstruct(period=date(2025,9,30),at=at,latest=original[-1]['amount_cny'],
            first_day=before_day,changes=changes,amount_basis='comparable_closing_or_ytd')
        value=Decimal(observed['value']) if observed['value'] is not None else None
        out['boundaries'][at]=value==expected
    if not all(out['boundaries'].values()):
        raise ValueError('official case temporal boundary mismatch')
    return out


def acceptance(settings,path,manifest,quality,*,write=False):
    result=dict(kind='csmar_manual_acceptance_v1',manifest=file_reference(settings,path),
                checker_sha256=sha256(Path(__file__)),source_bytes_checked=reconcile_bytes(settings,manifest,quality),
                case_checks=evidence_checks(settings,manifest,quality))
    if not write:
        return result
    receipt=path.parent/('acceptance-'+fingerprint(result)[:20]+'.json')
    with exclusive_file_lock(settings.state/'csmar_financial_v1.lock'):
        if receipt.exists():
            if read(receipt)!=result:
                raise ValueError('existing acceptance receipt differs')
        else:
            json_new(receipt,result)
    return result | {'receipt':file_reference(settings,receipt)}
