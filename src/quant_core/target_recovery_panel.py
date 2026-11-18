"""Apply verified field amounts to the three registered cohorts and reconcile both pools."""
import csv
import json
from collections import Counter
from pathlib import Path

import duckdb

from .annual_recovery_queue import RELEASE as ANNUAL
from .annual_recovery_verify import KEY, bind_month, reject
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_queue import NAME, RELEASE, parent_months

FIELD_GROUPS = {
    'profit': ('parent_profit_ttm_cny','consolidated_profit_ttm_cny'),
    'revenue': ('revenue_ytd_cny','prior_revenue_ytd_cny','parent_equity_end_cny',
                'parent_equity_prior_end_cny','assets_end_cny','assets_prior_end_cny'),
    'book': ('ordinary_book_cny',),
}
FIELDS = sum(FIELD_GROUPS.values(), ())
# 在已核准的目标日，只重算获得新底层金额的因子。
FORMULAS = {
    'bp': ('ordinary_book_cny / nullif(vendor_positive_market_cap_cny,0)',
           ('ordinary_book_cny',)),
    'ep': ('parent_profit_ttm_cny / nullif(vendor_positive_market_cap_cny,0)',
           ('parent_profit_ttm_cny',)),
    'parent_roe_ttm': ('CASE WHEN parent_equity_end_cny>0 AND parent_equity_prior_end_cny>0 THEN '
                       '2*parent_profit_ttm_cny/(parent_equity_end_cny+parent_equity_prior_end_cny) END',
                       ('parent_profit_ttm_cny','parent_equity_end_cny','parent_equity_prior_end_cny')),
    'roa_ttm': ('CASE WHEN assets_end_cny>0 AND assets_prior_end_cny>0 THEN '
                '2*consolidated_profit_ttm_cny/(assets_end_cny+assets_prior_end_cny) END',
                ('consolidated_profit_ttm_cny','assets_end_cny','assets_prior_end_cny')),
    'revenue_yoy': ('(revenue_ytd_cny-prior_revenue_ytd_cny) / nullif(abs(prior_revenue_ytd_cny),0)',
                    ('revenue_ytd_cny','prior_revenue_ytd_cny')),
}
PROOF_COLUMNS = KEY + ',report_period,field,new_value,pub,last_day,route,witness'


def sql_list(items):
    return ','.join("'"+k+"'" for k in items)


def read_evidence(con, reader, queue, sources):
    bind_ref(con, reader, 'target_days', reader.json(queue)['outputs']['days'])
    selects = []
    for name, ref in sources.items():
        doc = reader.json(ref)
        if doc['dependencies']['queue'] != queue:
            raise ValueError('Field evidence belongs to a different target queue')
        bind_ref(con, reader, 'proof_'+name, doc['outputs']['approved'])
        reject(con, 'SELECT 1 FROM proof_'+name+' WHERE field IS NULL OR field NOT IN ('+
               sql_list(FIELD_GROUPS[name])+')', 'Unexpected field from '+name)
        selects.append(f"SELECT month_key,{PROOF_COLUMNS},'{name}' AS source FROM proof_{name}")
    con.execute('CREATE TEMP TABLE all_proofs AS '+' UNION ALL '.join(selects)).fetchall()
    reject(con, 'SELECT 1 FROM all_proofs GROUP BY month_key,ord,field HAVING count(*)>1', 'Conflicting field proofs')
    reject(con, """SELECT 1 FROM all_proofs p LEFT JOIN target_days d USING(month_key,ord,security_id,
        stock_code,trade_date,report_period) WHERE d.ord IS NULL OR p.pub IS NULL OR p.pub>=p.trade_date::DATE
        OR p.last_day<p.trade_date::DATE OR p.last_day<p.pub OR d.first_disclosure IS NULL
        OR d.first_disclosure>=p.trade_date::DATE OR p.trade_date::DATE-p.report_period NOT BETWEEN 0 AND 250
        OR NOT coalesce(isfinite(p.new_value),false) OR nullif(trim(p.route),'') IS NULL OR nullif(trim(p.witness),'') IS NULL
        OR (p.source='book' AND d.cohort<>'book') OR (p.source='profit' AND d.cohort<>'profit_revenue')
        OR (p.source='revenue' AND d.cohort NOT IN ('revenue','profit_revenue'))""", 'Evidence outside its financial scope or time')
    previous = ' '.join(f"WHEN '{field}' THEN d.{field}" for field in FIELDS)
    reject(con, f'SELECT 1 FROM all_proofs p JOIN target_days d USING(month_key,ord) '
           f'WHERE CASE p.field {previous} END IS NOT NULL', 'Attempted to overwrite an annual field')


def pivot_fields(con, output, baseline_table, evidence_table, column_key, mapping):
    pivot = ','.join(f"max(new_value) FILTER(WHERE {column_key}='{key}') AS {col}" for key,col in mapping.items())
    updates = ','.join(f'coalesce(b.{col},p.{col}) AS {col}' for col in mapping.values())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE {output} AS WITH p AS (
        SELECT {KEY},{pivot} FROM {evidence_table} GROUP BY {KEY})
        SELECT b.* REPLACE({updates}) FROM {baseline_table} b LEFT JOIN p USING({KEY}) ORDER BY ord""").fetchall()


def project_month(con, month):
    con.execute('CREATE OR REPLACE TEMP TABLE amount_changes AS SELECT '+PROOF_COLUMNS+
                ' FROM all_proofs WHERE month_key=?', [month]).fetchall()
    pivot_fields(con, 'new_money', 'annual_money', 'amount_changes', 'field', {k:k for k in FIELDS})
    con.execute("""CREATE OR REPLACE TEMP TABLE target_factors AS SELECT ord,cohort,
                unnest(string_split(missing,',')) AS factor FROM target_days WHERE month_key=?""",[month]).fetchall()
    choices = ' '.join(f"WHEN '{key}' THEN {expr}" for key,(expr,_) in FORMULAS.items())
    deps = ','.join(f"('{factor}','{field}')" for factor,(_,fields) in FORMULAS.items() for field in fields)
    prior = ' '.join(f"WHEN '{factor}' THEN f.{col}" for factor,col in FEATURE_NAMES.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE factor_changes AS WITH impacted AS (
       SELECT DISTINCT p.ord,x.factor FROM amount_changes p JOIN (VALUES {deps}) x(factor,field) USING(field)
       JOIN target_factors t ON t.ord=p.ord AND t.factor=x.factor)
       SELECT m.ord,m.security_id,m.stock_code,m.trade_date,m.report_period,i.factor,
              CASE i.factor {choices} END AS new_value
       FROM impacted i JOIN new_money m USING(ord) JOIN annual_features f ON f.ord=m.ord
       WHERE CASE i.factor {prior} END IS NULL AND isfinite(new_value)""").fetchall()
    pivot_fields(con,'new_features','annual_features','factor_changes','factor',FEATURE_NAMES)


def month_counts(con, month):
    rows = []
    for pool, where in (('all',''),('price_volume','WHERE b.price_volume_valid')):
        cols = {k: f'isfinite({col})' for k,col in FEATURE_NAMES.items()}
        cols['all_eight'] = ' AND '.join(cols.values())
        expr = []
        for condition in cols.values():
            old = condition.replace('isfinite(', 'isfinite(b.')
            new = condition.replace('isfinite(', 'isfinite(n.')
            expr.extend((f'count_if(({old}) IS TRUE)', f'count_if(({new}) IS TRUE)',
                         f'count_if(({old}) IS NOT TRUE AND ({new}) IS TRUE)',
                         f'count_if(({old}) IS TRUE AND ({new}) IS NOT TRUE)'))
        result = con.execute(f"SELECT count(*),{','.join(expr)} FROM annual_features b JOIN new_features n USING({KEY}) {where}").fetchall()[0]
        for i,key in enumerate(cols):
            before,after,added,exited = (v or 0 for v in result[1+i*4:5+i*4])
            if exited or after!=before+added:
                raise ValueError('Existing factor coverage lost')
            rows.append(dict(month=month,pool=pool,factor=key,denominator=result[0],
                             before=before,after=after,added=added,exited=exited))
    return rows


def write_csv(path, rows):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def publish(settings, queue, sources):
    reader = PublicationReader(settings)
    annual = read(ANNUAL)
    if reader.json(queue)['dependencies']['parent'] != annual['panel'] or set(sources)!=set(FIELD_GROUPS):
        raise ValueError('Incomplete evidence or baseline mismatch')
    deps = dict(annual=annual['panel'], quality=annual['quality'], queue=queue, sources=sources, engine=sha256(Path(__file__)))
    folder = settings.mart / NAME / fingerprint(deps)
    monthly = []
    with exclusive_file_lock(settings.state/(NAME+'-panel.lock')), duckdb.connect(config=CONNECT) as con:
        read_evidence(con, reader, queue, sources)
        months = {}
        for month, refs in sorted(parent_months(reader).items()):
            dest = folder / month
            def produce(out):
                bind_month(con, reader, *refs)
                project_month(con, month)
                paths = {k:out/(k+'.parquet') for k in ('amount_changes','factor_changes')}
                for k,path in paths.items():
                    save(con,'FROM '+k+' ORDER BY ord,'+('field' if k=='amount_changes' else 'factor'),path)
                return paths, dict(coverage=month_counts(con,month))
            rec = checkpoint(settings,reader,dest,dict(run=fingerprint(deps),month=month,parent=refs[2]),produce)
            monthly.extend(rec['statistics']['coverage'])
            months[month] = file_reference(settings,dest/'manifest.json')

        def index(out):
            total = {}
            for row in monthly:
                key = row['pool'],row['factor']
                total.setdefault(key,Counter()).update({k: row[k] for k in ('denominator','before','after','added','exited')})
            baseline_summary = reader.json(reader.json(annual['quality'])['outputs']['summary'])
            for row in baseline_summary['coverage']:
                v = total[row['pool'],row['factor']]
                if (v['before'],v['denominator']) != (row['after'],row['denominator']):
                    raise ValueError('Different stock-day baseline')
            docs = {k:out/(k+'.json') for k in ('months','summary')}
            docs['monthly'] = out/'monthly.csv'
            json_new(docs['months'],months)
            json_new(docs['summary'],dict(version=NAME,coverage=[dict(pool=p,factor=f,**v) for (p,f),v in total.items()]))
            write_csv(docs['monthly'],monthly)
            return docs, dict(months=len(months))
        checkpoint(settings,reader,folder,deps,index)
    return dict(version=NAME,published=True,queue=queue,**sources,panel=file_reference(settings,folder/'manifest.json'))


def load_month(settings,month,*,view='model_features',price_volume_only=False):
    if view not in ('model_features','financial_inputs'):
        raise ValueError('Unknown financial view')
    pins = read(RELEASE)
    reader = PublicationReader(settings)
    manifest = reader.json(pins['panel'])
    refs = parent_months(reader)[month]
    item = reader.json(reader.json(manifest['outputs']['months'])[month])
    if (not pins['published'] or reader.json(pins['quality'])['dependencies']['panel'] != pins['panel']
            or manifest['dependencies']['annual'] != read(ANNUAL)['panel']
            or item['dependencies']['parent'] != refs[2] or item['dependencies']['month'] != month):
        raise ValueError('Parent month or release differs')
    with duckdb.connect(config=CONNECT) as con:
        bind_month(con,reader,*refs)
        if view == 'model_features':
            bind_ref(con,reader,'changes',item['outputs']['factor_changes'])
            pivot_fields(con,'result','annual_features','changes','factor',FEATURE_NAMES)
        else:
            bind_ref(con,reader,'changes',item['outputs']['amount_changes'])
            pivot_fields(con,'result','annual_money','changes','field',{k:k for k in FIELDS})
        where = ' WHERE price_volume_valid' if price_volume_only else ''
        return con.execute('SELECT * EXCLUDE(ord) FROM result'+where+' ORDER BY ord').fetchdf()


def verify(settings):
    from .target_recovery_verify import verify_release
    return verify_release(settings, read(RELEASE))


def export(settings):
    from .config import PROJECT_ROOT
    reader = PublicationReader(settings)
    pins = read(RELEASE)
    manifest = reader.json(pins['panel'])
    quality = reader.json(pins['quality'])
    if quality['dependencies']['panel'] != pins['panel']:
        raise ValueError('Different panel in the quality manifest')
    for name, filename in [('summary','target_recovery_summary.json'),('monthly','target_recovery_monthly.csv')]:
        (PROJECT_ROOT/'docs'/filename).write_bytes(reader.file(manifest['outputs'][name]).read_bytes())
    (PROJECT_ROOT/'docs/target_recovery_audit.json').write_bytes(reader.file(quality['outputs']['audit']).read_bytes())
    return {'months':manifest['statistics']['months']}
