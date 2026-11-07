"""Import manual files into the existing warehouse. The manifest is the publication boundary."""
import csv
import json
import os
import re
import shutil
import tempfile
import uuid
import zipfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT, within_root
from .csmar_quality import audit_events, event_view, profile, scalar
from .csmar_source import ANN, COMMON, DETAIL, FIELDS, LOCATORS, MAIN, csv_records, des_fields, encoding, inventory, table_name
from .lake import json_new, quote, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


KIND = 'csmar_financial_v1'
RELEASE = PROJECT_ROOT / 'config/csmar_financial_release_v1.json'
POLICY = PROJECT_ROOT / 'config/csmar_financial_v1.json'


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def scope_reference(settings):
    reader = FrozenReader(settings)
    release = read(PROJECT_ROOT / 'config/financial_release_v1.json')
    scope = reader.json(release['core'])['historical_scope']
    reader.file(scope)
    return scope


def case_evidence(settings):
    release = read(PROJECT_ROOT / 'config/financial_balance_scope_release_v1.json')['scope']
    if not within_root(settings.warehouse,release['path']).exists():
        return None, {}
    reader = FrozenReader(settings)
    ref = reader.json(release)['outputs']['field_sources']
    known = defaultdict(list)
    for fact in reader.json(ref):
        if (fact['security_id'],fact['period']) in [('002317.SZ','2020q4'),('601330.SH','2018q4')]:
            known[fact['security_id']+'/'+fact['period']].append({k:fact[k] for k in (
                'role','balance_date','amount_cny','scope','day','usable_from','pdf_sha256','page')})
    return ref, dict(known)


def source_inputs(folder, docs, mapping=None, export_info=None):
    source = inventory(folder, docs)
    tables = [table_name(m['name']) for item in source['inputs'] for m in item['members']
              if m['name'].lower().endswith('.csv')]
    if mapping:
        required = {'table','symbol','period','actual_first_date','des_sha256','filters'}
        if not required <= mapping.keys() or not isinstance(mapping['filters'], dict):
            raise ValueError('actual-date mapping requires native keys, dictionary hash and row filters')
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*',mapping['table']) or mapping['table'] in (*MAIN, ANN, DETAIL):
            raise ValueError('actual-date mapping must identify its own source table')
    source['tables_found'] = sorted(set(tables))
    source['missing'] = [t for t in MAIN if t not in tables]
    if not mapping or mapping['table'] not in tables:
        source['missing'].append('actual_report_publication_dates_and_dictionary')
    source['date_mapping'] = mapping
    info = dict(exported_at=None, query_conditions=None)
    if export_info:
        if set(export_info)-info.keys():
            raise ValueError('only exported_at and query_conditions are accepted as declared metadata')
        info.update(export_info)
    source['declared_export'] = info
    return source


def archive_file(stream, root, item):
    name = Path(item['name']).name
    path = within_root(root, Path(item['sha256']) / name)
    if path.exists():
        if path.stat().st_size != item['bytes'] or sha256(path) != item['sha256']:
            raise ValueError('archived input changed')
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / ('.pending-'+uuid.uuid4().hex)
    try:
        with tmp.open('xb') as out:
            shutil.copyfileobj(stream, out)
        if tmp.stat().st_size != item['bytes'] or sha256(tmp) != item['sha256']:
            raise ValueError('source changed during import')
        # Caller holds the publication lock. Existing originals are verified above.
        os.rename(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def archive_inputs(settings, registry):
    root = settings.raw / 'csmar'
    files, csvs, dictionaries = {}, defaultdict(dict), defaultdict(set)
    def register(stream, item):
        path = archive_file(stream, root, item)
        files[item['sha256']+'/'+Path(item['name']).name] = file_reference(settings, path)
        return path
    def member(path, item):
        name = Path(item['name']).name
        if name.lower().endswith('.csv'):
            csvs[table_name(name)][item['sha256']] = path
        elif '[des]' in name.lower() and name.lower().endswith('.txt'):
            dictionaries[table_name(name)].add(path)
    for item in registry['references'] + registry['inputs']:
        with Path(item['path']).open('rb') as f:
            original = register(f, item)
        if original.suffix.lower() == '.zip':
            with zipfile.ZipFile(original) as archive:
                for entry in item['members']:
                    with archive.open(entry['name']) as f:
                        member(register(f, entry), entry)
        else:
            member(original, item)
    return files, csvs, dictionaries


def copy_query(con, query, path, args=()):
    if path.exists():
        raise FileExistsError(path)
    con.execute(f'COPY ({query}) TO {quote(path)} (FORMAT PARQUET, COMPRESSION ZSTD)', args)


def convert(con, source, table, digest, des, tmp, target):
    codec = encoding(source)
    stream = csv_records(source, table, codec)
    header = next(stream)
    matches = [p for p in des if set(header) <= set(des_fields(p))]
    if not matches:
        raise ValueError(f'{table} export and DES column names do not match')
    metadata = dict(member_sha256=digest, encoding=codec, header=header, des_sha256=sorted(sha256(p) for p in matches),
                    extra_des_fields=sorted({k for p in matches for k in des_fields(p)} - set(header)))
    if table in (ANN, DETAIL):
        with source.open(encoding=codec,newline='') as handle:
            baseline=csv.reader(handle,strict=False)
            next(baseline)
            metadata['standard_permissive_widths']=dict(sorted(Counter(len(r) for r in baseline).items()))
    counts, quote_fields, failures = Counter(), Counter(), []
    good = tmp / 'records.csv'
    with source.open('rb') as f:
        header_end = len(f.readline())
    end = header_end
    with good.open('w', encoding='utf-8', newline='') as handle, closing(stream):
        writer = csv.writer(handle, quoting=csv.QUOTE_ALL)
        writer.writerow([*header, *LOCATORS])
        for location, row in stream:
            start, stop, line, last_line, status = location
            if start != end or stop <= start:
                raise ValueError('CSV source byte intervals are not exhaustive')
            end = stop
            counts[status] += 1
            if row is None:
                failures.append(dict(member=digest,start=start,end=stop,line=line,last_line=last_line,reason=status))
            else:
                if status=='recovered_text_quote':
                    quote_fields.update(h for h,v in zip(header,row) if '"' in v)
                writer.writerow([*row, *location])
    if end != source.stat().st_size:
        raise ValueError('unaccounted CSV bytes')
    sql_types = {h:'VARCHAR' for h in header}
    sql_types.update({h:'BIGINT' for h in LOCATORS[:-1]}, src_parse='VARCHAR')
    copy_query(con, "SELECT *, ? AS src_member FROM read_csv(?, columns=?, header=true, delim=',', "
               "quote='\"', escape='\"', auto_detect=false, nullstr='', max_line_size=16777216)", target,
               [digest, str(good), sql_types])
    metadata.update(logical_records=sum(counts.values()), parse=dict(counts), rejected=len(failures),
                    quote_fields_in_recovered_records=dict(quote_fields),header_bytes=header_end, byte_end=end)
    return header, metadata, failures


def latest_view(con, present):
    selects = []
    for field, (table, obj, code, _) in FIELDS.items():
        if table not in present or code not in present[table]:
            continue
        selects.append(f"""SELECT i.security_id,f.Stkcd, f.Accper, f.Typrep, f.IfCorrect,f.DeclareDate,
           {quote(field)} AS field, {quote(code)} AS native_field, {quote(table)} source_table,
           f."{code}" AS exported_value, f.src_member, f.src_start,
           CASE WHEN right(f.Accper,5)='01-01' THEN 'opening'
                WHEN right(f.Accper,5) IN ('03-31','06-30','09-30','12-31') THEN
                   {quote('closing' if obj=='1' else 'year_to_date_candidate')} ELSE 'unknown' END AS period_role
           FROM {table} f LEFT JOIN identity_map i ON f.Stkcd=i.symbol""")
    return ' UNION ALL '.join(selects)


def identity_view(con, path):
    con.read_parquet(str(path)).create_view('frozen_scope')
    con.execute("""CREATE TEMP VIEW identity_map AS SELECT left(stock_code,6) symbol, min(security_id) security_id
        FROM frozen_scope GROUP BY 1 HAVING count(distinct security_id)=1 AND count(distinct stock_code)=1""")


def default_manifest(settings):
    return FrozenReader(settings).file(read(RELEASE)['manifest'])


def check(settings, path):
    path = Path(path).resolve()
    manifest = read(path)
    key = fingerprint(manifest['dependencies'])
    if (manifest['kind'] != KIND or manifest['id'] != key or manifest['status'] != 'complete' or
            path != (settings.reports / KIND / key[:24] / 'manifest.json').resolve()):
        raise ValueError('invalid release identity or incomplete release')
    return manifest, validate_outputs(settings,manifest)


def validate_outputs(settings, manifest):
    reader = FrozenReader(settings)
    reader.file(manifest['dependencies']['identity_scope'])
    if manifest['dependencies']['official_cases']:
        reader.file(manifest['dependencies']['official_cases'])
    for ref in manifest['archived'].values():
        reader.file(ref)
    quality = reader.json(manifest['quality'])
    rejects = reader.json(manifest['rejects'])
    with duckdb.connect() as con:
        for name, refs in manifest['tables'].items():
            paths = [str(reader.file(ref)) for ref in refs]
            n = scalar(con,'SELECT count(*) FROM read_parquet(?,union_by_name=true)',[paths])
            if n != quality['tables'][name]['rows']:
                raise ValueError('published table count mismatch')
            parsed = quality['csv'][name]
            bad = sum(1 for r in rejects if r['member'] in {x['member_sha256'] for x in parsed})
            if sum(x['logical_records'] for x in parsed) != n+bad or sum(x['rejected'] for x in parsed)!=bad:
                raise ValueError('rejected records not reconciled')
        for name, ref in manifest['derived'].items():
            count = scalar(con,'SELECT count(*) FROM read_parquet(?)',[str(reader.file(ref))])
            if name=='events' and count!=quality['tables'][DETAIL]['rows']:
                raise ValueError('event expansion or loss')
    return quality


def import_files(settings, folder, docs, mapping=None, export_info=None):
    registry = source_inputs(folder, docs, mapping, export_info)
    scope = scope_reference(settings)
    official_ref, official = case_evidence(settings)
    code = {n:sha256(Path(__file__).with_name(n+'.py')) for n in
            ('csmar_source','csmar_financial','csmar_quality','csmar_pit','csmar_query')}
    dependencies = dict(source=registry, implementation=code, policy=sha256(POLICY), identity_scope=scope,
                        official_cases=official_ref)
    key = fingerprint(dependencies)
    report = settings.reports / KIND / key[:24]
    path = report / 'manifest.json'
    with exclusive_file_lock(settings.state / 'csmar_financial_v1.lock'):
        if path.exists():
            check(settings, path)
            return path, True
        entered = utc_now()
        archived, csvs, des = archive_inputs(settings, registry)
        if not csvs:
            raise ValueError('no CSV exports in specified input')
        attempt = uuid.uuid4().hex[:12]
        out = settings.core / KIND / key[:24] / attempt
        log = report / attempt
        out.mkdir(parents=True)
        log.mkdir(parents=True)
        tables, derived, headers, failures = {}, {}, {}, []
        quality = dict(tables={},csv={},unmapped_tables=[],missing=registry['missing'],
                       official_regression_references=official)
        policy = read(POLICY)
        quality['requested_inputs'] = policy['download']
        with duckdb.connect(config={'threads':2}) as con, tempfile.TemporaryDirectory(dir=out) as temp:
            identity_view(con, FrozenReader(settings).file(scope))
            for table, parts in sorted(csvs.items()):
                supported = table in HEADERS_SUPPORTED or (mapping and table == mapping['table'])
                if not supported:
                    quality['unmapped_tables'].append(table)
                    continue
                tables[table], quality['csv'][table] = [], []
                headers[table] = []
                for digest, source in sorted(parts.items()):
                    dest = out / f'{table}_{digest[:12]}.parquet'
                    header, meta, bad = convert(con,source,table,digest,des[table],Path(temp),dest)
                    if mapping and table==mapping['table']:
                        needed={mapping[k] for k in ('symbol','period','actual_first_date')} | set(mapping['filters'])
                        if not needed <= set(header) or mapping['des_sha256'] not in meta['des_sha256']:
                            raise ValueError('actual-date dictionary evidence mismatch')
                    headers[table] += [h for h in header if h not in headers[table]]
                    quality['csv'][table].append(meta)
                    failures.extend(bad)
                    tables[table].append(file_reference(settings,dest))
                con.read_parquet([str(settings.warehouse/r['path']) for r in tables[table]],
                                 union_by_name=True).create_view(table)
                quality['tables'][table] = profile(con,table,headers[table])
            if ANN in tables and DETAIL in tables:
                event_view(con)
                dest = out / 'events.parquet'
                copy_query(con,'SELECT * FROM csmar_events',dest)
                con.read_parquet(str(dest)).create_view('events')
                derived['events'] = file_reference(settings,dest)
                quality['events'] = audit_events(con)
            latest = latest_view(con,headers)
            if latest:
                dest = out / 'latest_corrected.parquet'
                copy_query(con,latest,dest)
                derived['latest_corrected'] = file_reference(settings,dest)
        quality['missing_core_fields'] = [code for table,_,code,_ in FIELDS.values() if code not in headers.get(table,[])]
        quality['research_status'] = 'missing_required_inputs' if registry['missing'] or quality['missing_core_fields'] else 'requires_source_acceptance'
        quality['factors'] = quality['models'] = 'not_run'
        json_new(log/'quality.json',quality)
        json_new(log/'rejected_records.json',failures)
        manifest = dict(kind=KIND,id=key,status='complete',entered_at=entered,completed_at=utc_now(),
                        dependencies=dependencies,archived=archived,tables=tables,derived=derived,
                        quality=file_reference(settings,log/'quality.json'),rejects=file_reference(settings,log/'rejected_records.json'))
        validate_outputs(settings,manifest)
        json_new(path,manifest)
    return path, False


HEADERS_SUPPORTED = (ANN, DETAIL, *MAIN, 'FS_Comscfi','FI_T2','FI_T5','FI_T6')
