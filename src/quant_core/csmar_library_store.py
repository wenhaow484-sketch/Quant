"""Content-addressed, resumable wide-table imports into the configured CSMAR warehouse."""
import csv
import re
import tempfile
import uuid
from collections import defaultdict
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import convert, default_manifest, read, scope_reference
from .csmar_library_inputs import register, scan
from .csmar_source import ANN, DETAIL, des_fields, encoding, table_name
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

KIND = 'csmar_wide_v1'

def is_sector_statement(table):
    return re.fullmatch(r'FS_[BSID]com(?:bas|ins|scfd|scfi)', table, re.IGNORECASE) is not None


def dictionary(path):
    """DES paragraphs can span lines. Retain the complete definition and its native field."""
    pattern = r'(?m)^[ \t]*([A-Za-z][A-Za-z0-9_]*)\s*\[([^\]\r\n]+)\]\s*[-－]\s*'
    body = path.read_text(encoding=encoding(path))
    found = list(re.finditer(pattern, body))
    result = {}
    for i, match in enumerate(found):
        end = found[i+1].start() if i+1 < len(found) else len(body)
        key, name = match.groups()
        if key in result:
            raise ValueError('duplicate DES field')
        result[key] = dict(name=name.strip(), definition=body[match.end():end].strip())
    return result


def source_table(name, choices, header):
    """A numbered continuation is a shard only with the matching DES in the same ZIP."""
    stem = table_name(name)
    fits = [key for key, path in choices.items() if
            (key == stem or re.fullmatch(re.escape(key)+r'[0-9]+', stem))
            and set(header) <= set(des_fields(path))]
    if stem in fits:
        return stem
    if len(fits) == 1:
        return fits[0]
    raise ValueError('missing or ambiguous native DES for '+stem)


def merged_registry(previous, incoming):
    result = {}
    for group in ('inputs', 'references'):
        keyed = {(r['path'], r['sha256']): r for r in previous.get(group, [])}
        for source in incoming:
            keyed.update({(r['path'],r['sha256']):r for r in source[group]})
        result[group] = [keyed[k] for k in sorted(keyed)]
    return result


def schema_key(table, fields):
    if table == ANN:
        return ['Symbol','DeclareDate','AnnouncementID','Title']
    if table == DETAIL:
        return ['Symbol','CorrectionAccouPeri','DeclareDate','ReportObject','StateTypeCode',
                'AccountingSubjectCode','AnnouncementID','ChgNum','SubjectType']
    if table == 'IAR_Rept':
        return ['Stkcd','Accper','Sctcd','Reptyp']
    if table == 'IAR_Forecdt':
        return ['Stkcd','Accper','Sctcd']
    if table.startswith('FN_'):
        return ['Stkcd','Accper','Typrep','DataSources','SubjectCode']
    if is_sector_statement(table):
        return ['Stkcd', 'EndDate', 'Typrep']
    if table.startswith(('FS_', 'FI_')):
        return [s for s in ('Stkcd','Accper','Typrep','Source') if s in fields]
    return []


def part_receipt(settings, con, table, digest, source, des, cached):
    recipe = dict(csv=digest, des=sha256(des), table=table,
                  decoder=sha256(Path(convert.__code__.co_filename)),
                  parser=sha256(Path(convert.__code__.co_filename).with_name('csmar_source.py')))
    target = settings.core / KIND / 'parts' / fingerprint(recipe)
    target.mkdir(parents=True, exist_ok=True)
    receipt = target/'part.json'
    if receipt.exists():
        rec = read(receipt)
        if rec['recipe'] != recipe:
            raise ValueError('part recipe mismatch')
        FrozenReader(settings).file(rec['parquet'])
        return rec
    if cached and recipe['des'] in cached['metadata']['des_sha256']:
        rec = dict(recipe=recipe, parquet=cached['parquet'], metadata=cached['metadata'],
                   rejected=cached['rejected'])
        FrozenReader(settings).file(rec['parquet'])
    else:
        with tempfile.TemporaryDirectory(dir=target) as tmp:
            output = target/(uuid.uuid4().hex+'.parquet')
            _, meta, rejects = convert(con,source,table,digest,[des],Path(tmp),output)
            rec = dict(recipe=recipe, parquet=file_reference(settings,output),metadata=meta,rejected=rejects)
    json_new(receipt,rec)
    return rec


def from_legacy(settings, path):
    manifest = read(path)
    reader = FrozenReader(settings)
    quality = reader.json(manifest['quality'])
    rejects = reader.json(manifest['rejects'])
    parts = {}
    for table, refs in manifest['tables'].items():
        for meta, ref in zip(quality['csv'][table],refs,strict=True):
            digest = meta['member_sha256']
            parts[(table,digest)] = dict(metadata=meta,parquet=ref,
                                         rejected=[r for r in rejects if r['member']==digest])
    return manifest,parts


def import_wide(settings, folders, docs, base=None, legacy_path=None, declared=None):
    """Union old registrations with supplied exports. Publish partial tables with explicit holds."""
    reader = FrozenReader(settings)
    legacy_path = legacy_path or default_manifest(settings)
    legacy, old_parts = from_legacy(settings,legacy_path)
    pinned=PROJECT_ROOT/'config/csmar_indicator_release_v1.json'
    if not base and pinned.is_file():
        ref=read(pinned)['wide']
        if (settings.warehouse/ref['path']).is_file():
            base=reader.file(ref)
    previous = read(base) if base else None
    if previous and (previous['kind']!=KIND or fingerprint(previous['dependencies'])!=previous['id']):
        raise ValueError('invalid base wide manifest')
    with exclusive_file_lock(settings.state/'csmar_financial_v1.lock'):
        entered = utc_now()
        incoming = [scan(p,docs) for p in folders]
        prior = previous['dependencies']['registry'] if previous else legacy['dependencies']['source']
        registry = merged_registry(prior,incoming)
        exports = dict(previous['dependencies']['exports']) if previous else {}
        for item in registry['inputs']:
            exports.setdefault(item['sha256'],dict(exported_at=None,query_conditions=None))
        for key, value in (declared or {}).items():
            if key not in exports or set(value) != {'exported_at','query_conditions'}:
                raise ValueError('declared export must be keyed by a registered archive hash')
            exports[key] = value
        deps = dict(registry=registry,exports=exports,scope=scope_reference(settings),
                    legacy=file_reference(settings,legacy_path),
                    importer=sha256(Path(__file__)),input_reader=sha256(Path(scan.__code__.co_filename)),
                    decoder=sha256(Path(convert.__code__.co_filename)),
                    parser=sha256(Path(convert.__code__.co_filename).with_name('csmar_source.py')))
        release_id = fingerprint(deps)
        dest = settings.reports / KIND / release_id[:24]
        dest.mkdir(parents=True,exist_ok=True)
        output = dest/'manifest.json'
        if output.exists():
            verify_wide(settings,read(output))
            return output, True
        archived = dict(legacy['archived'])
        if previous:
            archived.update(previous['archived'])
        # Only live input paths are opened; a deleted or renamed old file is read from its verified Raw.
        for group in incoming:
            register(settings,group,archived)
        def raw(item):
            return reader.file(archived[item['sha256']+'/'+Path(item['name']).name])
        parts, failures, members = defaultdict(dict), [], []
        with duckdb.connect(config={'threads':2,'memory_limit':'1200MB'}) as con:
            for item in registry['inputs']:
                if item.get('source_issue'):
                    failures.append(dict(archive=item['sha256'],name=item['name'],table=None,reason=item['source_issue']))
                    continue
                entries=item['members']
                sibling = [m for m in entries if '[des]' in m['name'].lower()]
                if not sibling and not item['name'].lower().endswith('.zip'):
                    sibling = [m for i in registry['inputs'] if Path(i['path']).parent==Path(item['path']).parent
                               and not i['name'].lower().endswith('.zip') for m in i['members'] if '[des]' in m['name'].lower()]
                alternatives=defaultdict(dict)
                for m in sibling:
                    alternatives[table_name(m['name'])][m['sha256']]=m
                choices={name:raw(next(iter(group.values()))) for name,group in alternatives.items() if len(group)==1}
                for m in entries:
                    if not m['name'].lower().endswith('.csv'):
                        continue
                    table=table_name(m['name'])
                    registration=dict(archive=item['sha256'],name=m['name'],sha256=m['sha256'])
                    try:
                        p=raw(m)
                        with p.open(encoding=encoding(p),newline='') as f:
                            header=next(csv.reader(f,strict=True))
                        table=source_table(m['name'],choices,header)
                        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*',table):
                            raise ValueError('unsafe native table name')
                        rec=part_receipt(settings,con,table,m['sha256'],p,choices[table],
                                         old_parts.get((table,m['sha256'])))
                        known=parts[table].get(m['sha256'])
                        if known and known['recipe']!=rec['recipe']:
                            raise ValueError('conflicting dictionaries for identical CSV')
                        parts[table][m['sha256']]=rec
                        members.append(dict(**registration,table=table,state='duplicate_content' if known else 'imported'))
                    except (ValueError,UnicodeError,csv.Error,duckdb.Error) as exc:
                        failures.append(dict(**registration,table=table,reason=str(exc)[:350]))
        manifest=dict(kind=KIND,id=release_id,dependencies=deps,entered_at=entered,completed_at=utc_now(),
                      archived=archived,parts=parts,members=members,failed=failures,
                      status='partial' if failures or any(part['rejected'] for d in parts.values() for part in d.values()) else 'complete')
        verify_wide(settings,manifest)
        json_new(output,manifest)
        return output,False


def verify_wide(settings, manifest):
    if manifest['kind']!=KIND or fingerprint(manifest['dependencies'])!=manifest['id']:
        raise ValueError('wide release identity mismatch')
    reader=FrozenReader(settings)
    reader.file(manifest['dependencies']['scope'])
    reader.file(manifest['dependencies']['legacy'])
    for ref in manifest['archived'].values():
        reader.file(ref)
    with duckdb.connect() as con:
        for table, d in manifest['parts'].items():
            for key, part in d.items():
                path=reader.file(part['parquet'])
                n=con.execute('SELECT count(*) FROM read_parquet(?)',[str(path)]).fetchone()[0]
                meta=part['metadata']
                if key!=meta['member_sha256'] or n+len(part['rejected'])!=meta['logical_records']:
                    raise ValueError('row reconciliation failed for '+table)
    return reader
