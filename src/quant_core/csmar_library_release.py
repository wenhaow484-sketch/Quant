"""Publish and open the bounded catalogue alongside the existing CSMAR financial release."""
from pathlib import Path
import re
import uuid

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import copy_query, identity_view, read
from .csmar_indicator_catalog import field_catalog, profile
from .csmar_library_store import verify_wide
from .csmar_quality import event_view
from .csmar_source import ANN, DETAIL
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

KIND='csmar_indicator_catalog_v1'
POLICY=PROJECT_ROOT/'config/csmar_indicator_candidates_v1.json'
RELEASE=PROJECT_ROOT/'config/csmar_indicator_release_v1.json'


def bind(con, reader, wide):
    for name,parts in wide['parts'].items():
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*',name):
            raise ValueError('invalid registered table')
        paths=[str(reader.file(p['parquet'])) for p in parts.values()]
        con.read_parquet(paths,union_by_name=True).create_view(name)
    identity_view(con,reader.file(wide['dependencies']['scope']))


def publish(settings, wide_path, manual_path, policy_path=POLICY):
    wide=read(wide_path)
    reader=verify_wide(settings,wide)
    manual,policy=read(manual_path),read(policy_path)
    source={r['sha256'] for r in wide['dependencies']['registry']['references'] if r['name'].lower().endswith('.pdf')}
    if set(manual)!=source:
        raise ValueError('manual field index does not cover exactly the registered PDF digests')
    code={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('csmar_library_release','csmar_indicator_catalog','csmar_library_store')}
    deps=dict(wide=file_reference(settings,wide_path),code=code,policy=sha256(policy_path),manual=sha256(manual_path),
              manual_extractor=sha256(PROJECT_ROOT/'scripts/csmar_manual_index.py'))
    key=fingerprint(deps)
    folder=settings.reports/KIND/key[:24]
    folder.mkdir(parents=True,exist_ok=True)
    output=folder/'manifest.json'
    with exclusive_file_lock(settings.state/'csmar_indicator_catalog.lock'):
        if output.exists():
            load_catalog(settings,file_reference(settings,output))
            return output,True
        attempt=folder/uuid.uuid4().hex[:12]
        attempt.mkdir()
        raw={r['sha256']:settings.warehouse/r['path'] for r in wide['archived'].values()}
        quality,fields={},[]
        legacy=reader.json(wide['dependencies']['legacy'])
        legacy_quality=reader.json(legacy['quality'])
        old_parts={t:{r['member_sha256'] for r in d} for t,d in legacy_quality['csv'].items()}
        with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as con:
            bind(con,reader,wide)
            for table,d in wide['parts'].items():
                header=list(dict.fromkeys(c for p in d.values() for c in p['metadata']['header']))
                stats=profile(con,table,header)
                stats['read_records']=sum(p['metadata']['logical_records'] for p in d.values())
                stats['quarantined_csv']=sum(len(p['rejected']) for p in d.values())
                stats['csv_members']=list(d)
                stats['truncation']='export filters and provider total unknown; ZIP integrity and all member rows reconciled'
                if stats['rows']+stats['quarantined_csv']!=stats['read_records']:
                    raise ValueError('source count mismatch')
                quality[table]=stats
                fields.extend(field_catalog(table,d,raw,manual,stats,policy))
            events=None
            if ANN in wide['parts'] and DETAIL in wide['parts']:
                if all(set(wide['parts'][t])==old_parts.get(t) for t in (ANN,DETAIL)):
                    events=legacy['derived']['events']
                    reader.file(events)
                else:
                    event_view(con)
                    path=attempt/'correction_events.parquet'
                    copy_query(con,'SELECT * FROM csmar_events',path)
                    events=file_reference(settings,path)
            if events and con.execute('SELECT count(*) FROM read_parquet(?)',[str(reader.file(events))]).fetchone()[0]!=quality[DETAIL]['rows']:
                raise ValueError('event row expansion or loss')
        if len({r['id'] for r in fields})!=len(fields) or len(fields)!=sum(len(v['fields']) for v in quality.values()):
            raise ValueError('catalogue does not reconcile to native columns')
        outputs={}
        for name,body in [('fields',fields),('quality',quality),('candidate_policy',policy),('manual_index',manual)]:
            path=attempt/(name+'.json')
            json_new(path,body)
            outputs[name]=file_reference(settings,path)
        manifest=dict(kind=KIND,id=key,dependencies=deps,outputs=outputs,events=events,
                      published_at=utc_now(),table_count=len(quality),field_count=len(fields),
                      local_use='licensed source; no labels or model output',wide_status=wide['status'])
        json_new(output,manifest)
    return output,False


def load_catalog(settings, ref=None):
    ref=ref or read(RELEASE)['catalog']
    reader=FrozenReader(settings)
    manifest=reader.json(ref)
    if manifest['kind']!=KIND or fingerprint(manifest['dependencies'])!=manifest['id']:
        raise ValueError('invalid catalogue manifest')
    wide=reader.json(manifest['dependencies']['wide'])
    if fingerprint(wide['dependencies'])!=wide['id']:
        raise ValueError('invalid data snapshot')
    values={k:reader.json(r) for k,r in manifest['outputs'].items()}
    return reader,manifest,wide,values


def search(fields, query, limit=60):
    token=query.casefold()
    return [r for r in fields if any(token in str(r[k]).casefold() for k in
            ('id','name','family','category','source_table'))][:limit]
