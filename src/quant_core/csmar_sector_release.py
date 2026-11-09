"""Immutable supplement to the frozen 250-day keys, with a sparse, auditable overlay."""
from datetime import date, timedelta
from itertools import batched
import json
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import cached_terms, checkpoint, pack
from .csmar_indicator_library import rows
from .csmar_indicator_pit import Unavailable, compute, dependencies
from .csmar_sector_statements import COLUMNS, PROJECT_IDS, PROTOCOL, RELEASE, SectorHistory, scope_for, visible_main
from .csmar_sector_audit import audit_controls, audit_sources
from .financial_factors import available_time
from .lake import json_new, parquet_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

KINDS = ('bank','broker','insurance','diversified')
TOL = 0.00000051


def aligned(col, old, status, project):
    """Native FI is the default source. Only named validation outcomes can promote a project definition."""
    val = project['value']
    if col == 'F081603B':
        return 'inherit', old
    if project['status'] == 'official_same_report_components_disagree':
        return ('official_conflict_exit', None) if old is not None else ('inherit', None)
    if val is None:
        return 'inherit', old
    independent = project['status']=='dated_filing_components'
    if old is None:
        if status == 'native_missing_despite_computable_inputs' or (
                status == 'native_definition_or_value_disagrees' and independent):
            return 'project_recovery', val
    elif abs(val-old) > TOL and independent:
        return 'official_value_change', val
    return 'inherit', old


def panel_sources(reader, protocol):
    parent = read(PROJECT_ROOT / protocol['parent'])
    base = reader.json(parent['panel'])
    if base['dependencies']['age'] != protocol['age_days'] or tuple(base['columns']) != COLUMNS:
        raise ValueError('wrong frozen panel release')
    months = {m:str(reader.file(reader.json(ref)['outputs']['panel'])) for m,ref in base['months'].items()}
    if sorted(months) != list(pd.period_range('2021-01','2026-10',freq='M').astype(str)):
        raise ValueError('incomplete frozen months')
    return parent['panel'], months


def controls_calendar(policy):
    dates = {(s, date.fromisoformat(v['day'])) for s,v in policy['revenue_controls'].items()}
    dates.update((v['security'],date.fromisoformat(v['day'])) for v in policy['comparative_holds'])
    rev = policy['known_revision']
    dates.add((rev['security'],date.fromisoformat(rev['revised'])))
    return pd.DataFrame([(s, d+timedelta(days=1)) for s,d in sorted(dates)], columns=['security_id','starts'])


def register_base(con, months, classes, calendar):
    con.execute("SET TimeZone='Asia/Shanghai'")
    con.read_parquet(list(months.values())).create_view('frozen_base', replace=True)
    con.read_parquet(str(classes)).create_view('source_classes', replace=True)
    con.register('review_dates', calendar)
    con.execute("""CREATE TEMP VIEW scoped AS SELECT b.*,
        CASE WHEN first_disclosure < trade_date::DATE AND F011201A_status!='actual_publication_conflict'
             THEN coalesce(c.kind,'unknown') ELSE 'unknown' END AS kind,
        coalesce((SELECT max(d.starts) FROM review_dates d
                  WHERE d.security_id=b.security_id AND d.starts<=b.trade_date::DATE),DATE '1900-01-01') AS epoch
        FROM frozen_base b LEFT JOIN source_classes c ON b.security_id=c.security_id AND
             b.stock_code=c.stock_code AND b.report_period=c.period""")


def classification(book, out):
    con = book.lib.con
    sector = pd.DataFrame([(sym, p, scope_for(k)) for (sym,p),k in book.kinds.items()],
                          columns=['symbol','period','kind'])
    con.register('sector_keys', sector)
    # General-only is a statement-source classification, not an issuer industry code.
    query = """WITH g AS (SELECT DISTINCT Stkcd symbol, Accper::DATE period FROM FS_Comins WHERE Typrep='A'),
        mapped AS (SELECT coalesce(s.symbol,g.symbol) symbol,coalesce(s.period,g.period) period,
                          coalesce(s.kind,'general_only') kind FROM sector_keys s FULL JOIN g USING(symbol,period)),
        ids AS (SELECT f.security_id, min(f.stock_code) stock_code FROM frozen_scope f JOIN identity_map i
                ON left(f.stock_code,6)=i.symbol AND f.security_id=i.security_id
                GROUP BY 1 HAVING count(DISTINCT f.stock_code)=1)
        SELECT ids.*,m.period,m.kind FROM mapped m JOIN ids ON left(ids.stock_code,6)=m.symbol"""
    con.execute(f'COPY ({query}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)', [str(out)])


def revised_factor(book, issuer, spec, period, stamp, old):
    rev = book.policy['known_revision']
    selected = (rev['term'],date.fromisoformat(rev['period'])) in dependencies(spec,period)
    visible = stamp >= available_time(rev['revised'])
    if not selected or not visible or old is None:
        return 'inherit', old, selected and visible
    try:
        parts = [book.revision_term(issuer,n,p,stamp) for n,p in dependencies(spec,period)]
        value = float(compute(spec,period,[p['value'] for p in parts]))
    except Unavailable:
        return 'official_conflict_exit', None, True
    return ('official_value_change', value, True) if abs(old-value)>TOL else ('inherit', old, True)


def build_states(book, con, path):
    rev = book.policy['known_revision']
    q = """SELECT * EXCLUDE(n) FROM (
        SELECT security_id,stock_code,state_day,epoch,kind,report_period,trade_date::DATE AS first_day,
        """ + ','.join(c+','+c+'_status' for c in COLUMNS) + """,
        row_number() OVER(PARTITION BY security_id,state_day,epoch ORDER BY trade_date) n
        FROM scoped WHERE kind IN ('bank','broker','insurance','diversified') OR security_id=?)
        WHERE n=1 ORDER BY security_id,first_day"""
    grouped = {}
    for row in rows(con,q,[rev['security']]):
        grouped.setdefault(row['security_id'],[]).append(row)
    specs = {s['id'].split('.')[-1]:s for s in book.lib.specs.values() if s['role']=='primary'}
    states = []
    for group in batched(grouped,24):
        issuers = book.lib.issuers(group,book.lib.policy['first_period'],'2026-09-30')
        for sec in group:
            issuer = issuers.get(sec)
            if issuer:
                cached_terms(issuer, [])
            for row in grouped[sec]:
                stamp = pd.Timestamp(row['first_day'],tz='Asia/Shanghai') + pd.Timedelta(hours=15,minutes=1)
                record = {k:row[k] for k in ('security_id','state_day','epoch','report_period','kind')}
                record.update(revised_term_visible=False, revised_dependency=False)
                reason = None
                try:
                    period = visible_main(issuer,stamp,book.policy)
                    if period != row['report_period']:
                        raise ValueError('selected latest report differs from frozen baseline')
                except Unavailable as exc:
                    period,reason = None,str(exc)
                if sec == rev['security'] and stamp >= available_time(rev['revised']):
                    p = date.fromisoformat(rev['period'])
                    fact = book.revision_term(issuer,rev['term'],p,stamp)
                    record['revised_term_visible'] = fact['version_path']=='dated_comparative_restatement'
                for col in COLUMNS:
                    old = row[col]
                    proj = dict(value=None,status=reason or 'outside_sector_scope',evidence=None,parts=[])
                    action, value = 'inherit', old
                    if period and row['kind'] in KINDS:
                        proj = book.formula(issuer,row['stock_code'][:6],row['kind'],specs[col],period,stamp)
                        action,value = aligned(col,old,row[col+'_status'],proj)
                    elif period and sec == rev['security']:
                        action,value,used = revised_factor(book,issuer,specs[col],period,stamp,old)
                        record['revised_dependency'] |= used
                    record.update({col+'_action':action,col+'_override':value if action!='inherit' else None,
                                   col+'_project':proj['value'],col+'_project_status':proj['status'],
                                   col+'_lineage':pack(dict(id=PROJECT_IDS[col],evidence=proj['evidence'],
                                                          components=proj['parts']))})
                states.append(record)
    frame = pd.DataFrame(states)
    if frame.duplicated(['security_id','state_day','epoch']).any():
        raise ValueError('duplicate overlay state')
    for col in COLUMNS:
        frame[col+'_override'] = frame[col+'_override'].astype('float64')
        frame[col+'_project'] = frame[col+'_project'].astype('float64')
    parquet_new(frame,path)


def register_panel(con, path):
    con.read_parquet(str(path)).create_view('sector_states',replace=True)
    projection = []
    for col in COLUMNS:
        projection.extend([f"CASE WHEN s.{col}_action != 'inherit' THEN s.{col}_override ELSE b.{col} END AS new_{col}",
                           f"coalesce(s.{col}_action,'inherit') AS {col}_action", f's.{col}_project',
                           f's.{col}_project_status'])
    con.execute(f"""CREATE TEMP VIEW sector_panel AS SELECT b.*,{','.join(projection)},
        coalesce(s.revised_term_visible,false) AS revised_term_visible,
        coalesce(s.revised_dependency,false) AS revised_dependency
        FROM scoped b LEFT JOIN sector_states s ON b.security_id=s.security_id AND b.state_day=s.state_day
             AND b.epoch=s.epoch""")


def coverage(con, folder):
    # Materialize a compact boolean surface once for all denominator and migration views.
    flags = []
    for col in COLUMNS:
        flags += [f'{col} IS NOT NULL AS old_{col}',f'new_{col} IS NOT NULL AS valid_{col}',
                  f'abs(new_{col}-{col})>{TOL} AS change_{col}']
    for key,op in [('any',' OR '),('all',' AND ')]:
        flags += ['('+op.join(c+' IS NOT NULL' for c in COLUMNS)+') AS old_'+key,
                  '('+op.join('new_'+c+' IS NOT NULL' for c in COLUMNS)+') AS valid_'+key]
        common = ' OR '.join(f'coalesce(abs(new_{c}-{c})>{TOL},false)' for c in COLUMNS)
        flags.append(f'({common}) AS change_{key}')
    con.execute(f"""CREATE TEMP TABLE flags AS SELECT security_id,trade_date::DATE d,stage,kind,price_volume_valid,
        {','.join(flags)},F081603B_project IS NOT NULL AS new_revenue,
        revised_term_visible,revised_dependency FROM sector_panel""")
    keys = con.execute('SELECT count(*),count(distinct(security_id,d)),count_if(price_volume_valid) FROM flags').fetchall()[0]
    baseline = con.execute('SELECT count_if(old_all),count_if(price_volume_valid AND old_all) FROM flags').fetchall()[0]
    if keys != (6939945,6939945,6566854) or baseline != (4007797,3890000):
        raise ValueError('candidate keys, price-valid denominator, or pinned old all-four count differs')
    measures = [*COLUMNS,'any','all']
    outputs = []
    segments = {}
    for pool,where in [('all','true'),('price_valid','price_volume_valid')]:
        for group,expression,extra in [('full',"'all'",'true'),('stage','stage','true'),('year',"strftime(d,'%Y')",'true'),
                    ('month',"strftime(d,'%Y-%m')",'true'),('april',"'all_aprils'",'month(d)=4'),
                    ('template','kind','true')]:
            group_col = expression+' AS segment'
            select = ['count(*) AS n','count_if(new_revenue) AS separate_revenue',
                      'count_if(revised_term_visible) AS revised_term_visible','count_if(revised_dependency) AS revised_dependency']
            for m in measures:
                a,b = 'old_'+m,'valid_'+m
                conditions = [a,b,f'NOT {a} AND {b}',f'{a} AND NOT {b}',f'{a} AND {b} AND change_{m}',f'NOT {a} AND NOT {b}']
                for k,cond in zip(('old','new','recovered','exited','changed','still_missing'),conditions):
                    select.append(f'count_if({cond}) AS {k}_{m}')
            observed = rows(con,f"SELECT {group_col},{','.join(select)} FROM flags WHERE {where} AND {extra} GROUP BY 1 ORDER BY 1",[])
            present = {row['segment'] for row in observed}
            if pool=='all':
                segments[group] = present
            for missing in sorted(segments[group]-present):
                observed.append(dict(segment=missing,n=0))
            for row in observed:
                for m in measures:
                    v = {k:int(row.get(f'{k}_{m}') or 0) for k in ('old','new','recovered','exited','changed','still_missing')}
                    if v['new']-v['old']!=v['recovered']-v['exited']:
                        raise ValueError('migration totals do not reconcile')
                    outputs.append(dict(pool=pool,group=group,segment=row['segment'],metric=m,n=row['n'],**v,
                             old_pct=100*v['old']/row['n'] if row['n'] else None,
                             new_pct=100*v['new']/row['n'] if row['n'] else None,
                             separate_revenue=int(row.get('separate_revenue') or 0),
                             revised_term_visible=int(row.get('revised_term_visible') or 0),
                             revised_dependency=int(row.get('revised_dependency') or 0)))
    result=folder/'coverage.parquet'
    parquet_new(pd.DataFrame(outputs),result)
    return result


def build(settings):
    with SectorHistory(settings) as book, exclusive_file_lock(settings.state/'csmar-sector-v1.lock'):
        parent,months = panel_sources(book.reader,book.policy)
        deps = dict(parent=parent,catalog=book.policy['catalog'],originals=book.revision_ref,
                    protocol=sha256(PROTOCOL),parent_rules=book.parent_rules,
                    engine={p.name:sha256(p) for p in (Path(__file__),Path(__file__).with_name('csmar_sector_statements.py'),
                                                       Path(__file__).with_name('csmar_sector_audit.py'))})
        folder = settings.mart/'csmar_sector_statements_v1'/fingerprint(deps)
        def produce(out):
            classes,states = out/'classes.parquet',out/'states.parquet'
            classification(book,classes)
            con = book.lib.con
            register_base(con,months,classes,controls_calendar(book.policy))
            build_states(book,con,states)
            register_panel(con,states)
            summary = coverage(con,out)
            audit = out/'sources.json'
            json_new(audit,dict(published_at=utc_now(),mapping=book.mappings,templates=book.policy['templates'],
                                **json.loads(pack(audit_sources(book))),**json.loads(pack(audit_controls(book))),
                                filing_revision=book.cells,cutoff=book.policy['correction_through'],
                                original_months=parent,field_catalog=book.catalog['outputs']['fields'],
                                native_quality=book.catalog['outputs']['quality'],wide=book.catalog['dependencies']['wide']))
            return dict(classes=classes,states=states,coverage=summary,sources=audit),dict(months=len(months),model_runs=0)
        checkpoint(settings,book.reader,folder,deps,produce)
        return file_reference(settings,folder/'manifest.json')


def open_release(settings):
    reader = FrozenReader(settings)
    ref = read(RELEASE)['supplement']
    manifest = reader.json(ref)
    policy = read(PROTOCOL)
    if manifest['dependencies']['protocol']!=sha256(PROTOCOL):
        raise ValueError('registered sector study protocol changed')
    if any(sha256(Path(__file__).with_name(name))!=expected for name,expected in manifest['dependencies']['engine'].items()):
        raise ValueError('registered supplement implementation changed')
    base,months = panel_sources(reader,policy)
    if base!=manifest['dependencies']['parent']:
        raise ValueError('wrong frozen baseline')
    paths = {k:reader.file(v) for k,v in manifest['outputs'].items()}
    return manifest, months, paths


def open_panel(settings):
    _,months,paths = open_release(settings)
    con=duckdb.connect(config={'threads':3,'memory_limit':'1800MB'})
    try:
        register_base(con,months,paths['classes'],controls_calendar(read(PROTOCOL)))
        register_panel(con,paths['states'])
        return con
    except BaseException:
        con.close()
        raise
