"""由同一组供应商版本和严格字段账本产生两种探索视图。每日输出左连冻结证券日。"""
from datetime import date
from itertools import groupby
import json
import math
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .financial_exploration import FIELDS, PAIR, PLAN, inputs
from .financial_factors import FinancialState, Missing, MAX_REPORT_AGE, check_comparable
from .financial_filing_subjects import read
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

TEMPLATE = ('current_assets IS NOT NULL AND current_liabilities IS NOT NULL AND operating_cost IS NOT NULL '
            'AND revenue IS NOT NULL AND cash_from_sales IS NOT NULL AND parent_profit IS NOT NULL')


def save(con, query, path):
    if path.exists():
        raise FileExistsError(path.name)
    con.execute('COPY ('+query+') TO ? (FORMAT PARQUET, COMPRESSION ZSTD)',[str(path)])


def field_route(raw, guard, supported):
    """供方日期和公告日期独立；财务模板只赋探索用途，原始未知仍在旧分区。"""
    if guard:
        return guard
    if raw['conflict']:
        return 'same_day_field_conflict'
    if raw['bad_date']:
        return 'invalid_supplier_date'
    if not raw['exists']:
        return 'no_supplier_event'
    if raw['value'] is None:
        return 'partial_statement' if raw['partial'] else 'supplier_field_missing'
    if not math.isfinite(raw['value']):
        return 'nonfinite_amount'
    if not supported:
        return 'unverified_statement_scope_or_unit'
    if raw['field']=='total_assets' and not raw['balance_ok']:
        return 'balance_identity_failed_or_missing'
    return 'valid'


def next_state(prior, source_value,status,tier,origin,*,skip=False,proof=None):
    if skip and prior is not None:
        return prior
    if status!='valid':
        return status
    if (isinstance(prior,tuple) and prior[0]==source_value and prior[1]['tier']==tier
            and (proof is None or proof.get('fact_id')==prior[1].get('fact_id'))):
        return prior
    source=dict(key=origin,tier=tier)
    if proof is not None:
        source.update({k:proof[k] for k in ('currency','scope','accounting_standard','document_sha256','fact_id')})
    return (source_value,source)


def controls(con,parts,cells,spec):
    con.execute('CREATE TEMP TABLE raw AS SELECT * FROM read_parquet(?)',[parts])
    if con.execute('SELECT min(report_period),max(report_period) FROM raw').fetchone()!=(spec['first_period'],spec['last_period']):
        raise ValueError('归档报告期与冻结方案不同')
    con.execute('CREATE TEMP TABLE approved AS SELECT * FROM read_parquet(?) WHERE admission_class=\'B\'',
                [str(cells)])
    out={}
    for field in FIELDS:
        rows=con.execute(f"""SELECT right(a.report_period,1),count(distinct a.security_id),
            count(distinct (a.security_id,a.report_period)),count(distinct a.security_id) FILTER
            (WHERE a.format='industrial_statement') FROM approved a JOIN raw r ON a.supplier_version_id=r.version_id
            WHERE a.field=? AND a.scope='consolidated' AND a.currency='CNY' AND a.accounting_standard='PRC_CAS'
            AND a.period_basis=? AND a.original_unit IS NOT NULL AND abs(a.amount_cny-r.{field})<=0.011
            AND {TEMPLATE} AND balance_check='pass' GROUP BY 1""",
            [field,'instant' if field=='total_assets' else 'ytd']).fetchall()
        form_issuers=con.execute(f"""SELECT count(distinct a.security_id) FROM approved a JOIN raw r
            ON a.supplier_version_id=r.version_id WHERE a.field=? AND a.format=? AND {TEMPLATE}
            AND a.scope='consolidated' AND a.currency='CNY' AND a.accounting_standard='PRC_CAS'""",
            [field,spec['semantic_controls']['positive_format']]).fetchone()[0]
        policy=spec['semantic_controls']
        for q,issuers,pairs,direct in rows:
            out[field,q]=dict(field=field,quarter=q,issuers=issuers,issuer_periods=pairs,
                directly_classified_issuers_in_quarter=direct,classified_issuers_across_quarters=form_issuers,
                eligible=issuers>=policy['min_issuers'] and pairs>=policy['minimum_independent_matched_issuer_periods']
                         and form_issuers>=policy['min_issuers'])
    return out


def inventory(con,meta,fields,cutoff):
    con.execute('CREATE TEMP TABLE meta AS SELECT * FROM read_parquet(?)',[str(meta)])
    statistics={}
    statistics['archive']=con.execute('''SELECT count(*) AS versions,count(distinct r.stock_code) AS codes,
        count(distinct r.security_id) AS identities,count(distinct report_period) AS quarters,
        count(distinct (r.security_id,report_period)) AS issuer_periods,
        count(*) FILTER(WHERE announced_on<report_end OR announced_on>?) AS invalid_dates,
        count(*) FILTER(WHERE balance_check='fail') AS balance_fail,
        count(*) FILTER(WHERE balance_check='missing') AS balance_missing,
        count(*) FILTER(WHERE announced_on<try_cast(listed_date AS DATE)) AS prelisting_versions,
        count(*) FILTER(WHERE announced_on>try_cast(de_listed_date AS DATE)) AS post_delisting_versions,
        count(distinct r.stock_code) FILTER(WHERE delisted_aux) AS delisted_codes
        FROM raw r LEFT JOIN meta m USING(stock_code)''',[cutoff]).df().iloc[0].to_dict()
    groups=con.execute("""SELECT count(*) FILTER(WHERE n>1),max(n) FROM
        (SELECT security_id,report_period,count(distinct announced_on) n FROM raw GROUP BY ALL)""").fetchone()
    statistics['multi_date_issuer_periods'],statistics['most_dates']=groups
    statistics['raw_scope_unit_currency']=con.execute('SELECT scope,reported_unit,reported_currency,statement_package,'
        'accounting_standard,count(*) AS rows FROM raw GROUP BY ALL').df().to_dict('records')
    nonnull=','.join(f'count({f}) AS {f}' for f in fields)
    query=f"""SELECT report_period,coalesce(m.industry,'unknown') AS industry,coalesce(m.board,'unknown') AS board,
          count(*) AS versions,count(distinct r.security_id) AS issuers,{nonnull},
          count(*) FILTER(WHERE balance_check='fail') AS balance_fail FROM raw r LEFT JOIN meta m USING(stock_code)
          GROUP BY ALL"""
    return statistics,query


def sample_holds(con,reader,audit,spec):
    rows=set()
    for ref in audit['packages']:
        package=reader.json(ref)
        for d in package['review']['details']:
            if not spec['first_period']<=d['period']<=spec['last_period']:
                continue
            if d['status'] in ('amount_difference','omitted_current_or_changed','supplier_conflict','supplier_missing_field'):
                sid=package['package']['security_id']
                if d['field'] not in FIELDS:
                    raise ValueError('未登记的抽样字段')
                if d['status']=='omitted_current_or_changed':
                    prior=con.execute(f"""SELECT {d['field']} FROM raw WHERE security_id=? AND report_period=?
                        AND announced_on::DATE<?::DATE QUALIFY dense_rank() OVER(ORDER BY announced_on DESC)=1""",
                        [sid,d['period'],d['day']]).fetchall()
                    if prior and all(v is not None and abs(float(v)-d['original_cny'])<=.011 for v, in prior):
                        continue
                rows.add((sid,d['period'],d['day'],d['field'],d['status'],d['original_cny']))
    return pd.DataFrame(sorted(rows),columns=['security_id','report_period','day','field','finding','expected'])


def facts_query(con, journal, controls_table, cutoff, holds):
    con.register('calibrated',pd.DataFrame(list(controls_table.values())))
    con.register('sample_holds',holds)
    con.execute("""CREATE TEMP TABLE strict_fields AS SELECT security_id,report_period,disclosure_date::DATE AS day,
        field,action AS strict_action,status AS strict_status,value AS strict_value,source AS strict_proof
        FROM read_parquet(?) WHERE field IN ('net_profit','operating_cashflow','total_assets')
        AND report_period BETWEEN (SELECT min(report_period) FROM raw) AND (SELECT max(report_period) FROM raw)
        AND disclosure_date::DATE<=?::DATE""",[str(journal),cutoff])
    con.execute(f"""CREATE TEMP TABLE grouped AS SELECT security_id,report_period,announced_on::DATE AS day,
        min(stock_code) AS stock_code,list(version_id ORDER BY version_id) AS supplier_versions,
        list(distinct if_adjusted ORDER BY if_adjusted) AS supplier_flags,min(retrieved_at) AS retrieved_at,
        bool_or(announced_on<report_end OR announced_on>?) AS bad_date,
        bool_and(balance_check='pass') AS balance_ok,bool_or({TEMPLATE} AND balance_check='pass') AS ordinary,
        bool_and((scope IN ('unverified_unless_field_evidence','consolidated') AND
            reported_unit IN ('unspecified_by_supplier','元') AND reported_currency IN ('unspecified_by_supplier','CNY') AND
            accounting_standard IN ('unspecified_by_supplier','PRC_CAS') AND
            statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE) AS compatible_package,
        bool_or(current_assets IS NULL AND current_liabilities IS NULL AND total_assets IS NOT NULL
                AND net_profit IS NOT NULL) AS other_format,
        {','.join(f'min({f}) AS {f},count(distinct {f}) + max(({f} IS NULL)::INT)>1 AS conflict_{f}' for f in FIELDS)},
        bool_and(if_adjusted=1 AND net_profit IS NULL AND parent_profit IS NULL AND revenue IS NULL
                 AND operating_profit IS NULL AND pretax_profit IS NULL AND total_revenue IS NULL
                 AND operating_cost IS NULL AND income_tax IS NULL AND admin_expense IS NULL
                 AND finance_expense IS NULL AND rd_expense IS NULL AND selling_expense IS NULL
                 AND credit_impairment IS NULL AND asset_impairment IS NULL AND adjusted_parent_profit IS NULL) AS partial_profit,
        bool_and(if_adjusted=1 AND operating_cashflow IS NULL AND cash_from_sales IS NULL AND capex_paid IS NULL
                 AND investing_cashflow IS NULL AND financing_cashflow IS NULL AND cash_equivalents_change IS NULL) AS partial_cash
        FROM raw GROUP BY security_id,report_period,announced_on""",[cutoff])
    con.execute("""CREATE TEMP TABLE profiled AS SELECT *,last_value(CASE WHEN NOT compatible_package THEN false WHEN ordinary THEN true
            WHEN other_format THEN false END IGNORE NULLS) OVER(PARTITION BY security_id,report_period ORDER BY day
            ROWS UNBOUNDED PRECEDING) AS recognized FROM grouped""")
    arms=[]
    for f,partial in zip(FIELDS,('partial_profit','partial_cash','false')):
        arms.append(f"""SELECT security_id,report_period,day,'{f}' AS field,stock_code,supplier_versions,
                supplier_flags,retrieved_at,bad_date,balance_ok,recognized,{f} AS native_value,
                conflict_{f} AS same_day_conflict,{partial} AS partial FROM profiled""")
    return """WITH supplied AS ("""+' UNION ALL '.join(arms)+"""), problems AS (
        SELECT security_id::VARCHAR AS security_id,report_period::VARCHAR AS report_period,day::DATE AS day,
        field::VARCHAR AS field,string_agg(DISTINCT finding::VARCHAR,'+' ORDER BY finding::VARCHAR) AS finding,
        CASE WHEN count(distinct expected)=1 THEN min(expected)::DOUBLE END AS expected FROM sample_holds GROUP BY ALL),
        dates AS (SELECT security_id,report_period,day,field FROM supplied UNION
                  SELECT security_id,report_period,day,field FROM strict_fields UNION
                  SELECT security_id,report_period,day,field FROM problems), all_rows AS (
        SELECT d.*,s.stock_code,s.supplier_versions,s.supplier_flags,
        s.retrieved_at,s.bad_date,s.balance_ok,s.recognized,s.native_value,s.same_day_conflict,s.partial,
        e.strict_action,e.strict_status,e.strict_value,e.strict_proof,h.finding,h.expected FROM dates d
        LEFT JOIN supplied s USING(security_id,report_period,day,field)
        LEFT JOIN strict_fields e USING(security_id,report_period,day,field)
        LEFT JOIN problems h USING(security_id,report_period,day,field))
        SELECT a.*,coalesce(a.recognized AND c.eligible,false) AS supported,
        last_value(CASE WHEN finding IS NOT NULL THEN 'sample_field_discrepancy' WHEN strict_status='valid' THEN '' WHEN strict_action='quarantined' OR
           strict_status IN ('same_day_field_conflict','balance_identity_failed','independent_check_failed')
           THEN strict_status END IGNORE NULLS) OVER(PARTITION BY a.security_id,a.report_period,a.field ORDER BY day
           ROWS UNBOUNDED PRECEDING) AS field_guard
        FROM all_rows a LEFT JOIN calibrated c ON a.field=c.field AND right(a.report_period,1)=c.quarter
        ORDER BY a.security_id,day,report_period,a.field"""


def process_day(states, batch, periods):
    for row in batch:
        sid,period,day,field,value,exists,bad,bal,conflict,partial,supported,guard,strict,official,proof=row
        q=periods[period]
        raw=dict(field=field,value=value,exists=exists,bad_date=bad,balance_ok=bal,conflict=conflict)
        raw['partial']=partial
        status=field_route(raw,guard,supported)
        key=f'{period}/{field}/{day.isoformat()}'
        for channel,state in states.items():
            fields=state.periods.setdefault(q,{})
            prev=fields.get(field)
            if channel=='tiered' and strict=='valid' and not conflict and guard!='sample_field_discrepancy':
                fields[field]=next_state(prev,official,'valid','filing_verified',key,proof=json.loads(proof))
                continue
            current=status
            skip=current in ('partial_statement','no_supplier_event')
            if strict=='valid' and channel=='supplier':
                if exists and value is not None and abs(value-official)>.011:
                    current,skip='official_supplier_disagreement',False
                elif not exists and (not isinstance(prev,tuple) or abs(prev[0]-official)>.011):
                    current,skip='supplier_omitted_official_field',False
            if (channel=='tiered' and current=='valid' and isinstance(prev,tuple)
                    and prev[0]==value and prev[1]['tier']=='filing_verified'):
                continue
            fields[field]=next_state(prev,value,current,'supplier_exploratory',key,skip=skip)
    latest=max(states['tiered'].periods)
    result=dict(security_id=sid,day=day,report_period=str(latest).lower(),report_end=latest.end_time.date())
    for channel in ('supplier','tiered'):
        state=states[channel]
        for label,factor in zip(('profit','cash'),PAIR):
            used={}
            try:
                val=state.calculate(factor,latest,used)
                if not math.isfinite(val):
                    raise Missing('nonfinite_factor')
                filing={k:p for k,p in used.items() if p['tier']=='filing_verified'}
                check_comparable(filing)
                if len(filing)<len(used) and any(p['accounting_standard']!='PRC_CAS' for p in filing.values()):
                    raise Missing('cross_filing_accounting_basis_unverified')
                grade='filing_verified' if len(filing)==len(used) else 'supplier_exploratory'
                status='valid'
            except Missing as exc:
                val,grade,status=None,'blocked',str(exc)
            prefix=channel+'_'+label
            result.update({prefix:val,prefix+'_tier':grade,prefix+'_status':status,
                           prefix+'_sources':'|'.join(p['tier']+':'+p['key'] for p in used.values())})
            if (channel=='tiered' and status=='cross_filing_accounting_basis_unverified'
                    and result['supplier_'+label] is not None):
                for suffix in ('','_tier','_status','_sources'):
                    result[prefix+suffix]=result['supplier_'+label+suffix]
    return result


def make_events(con, facts, out, spec):
    periods={str(p).lower():p for p in pd.period_range(spec['first_period'],spec['last_period'],freq='Q')}
    cursor=con.cursor()
    cursor.execute("""SELECT security_id,report_period,day,field,native_value,supplier_versions IS NOT NULL,
        bad_date,balance_ok,same_day_conflict,partial,supported,field_guard,strict_status,strict_value,strict_proof
        FROM read_parquet(?) ORDER BY security_id,day,report_period,field""",[str(facts)])
    def stream():
        while rows:=cursor.fetchmany(8192):
            yield from rows
    pending=[]
    first=True
    def flush():
        nonlocal first
        chunk=pd.DataFrame(pending)
        for c in ('tiered_profit','tiered_cash','supplier_profit','supplier_cash'):
            chunk[c]=pd.to_numeric(chunk[c]).astype(float)
        con.register('chunk',chunk)
        con.execute(('CREATE TEMP TABLE events AS SELECT * FROM chunk' if first else 'INSERT INTO events SELECT * FROM chunk'))
        first=False
        pending.clear()
    for _,issuer in groupby(stream(),key=lambda r:r[0]):
        states={c:FinancialState(fields=FIELDS) for c in ('supplier','tiered')}
        for _,daily in groupby(issuer,key=lambda r:r[2]):
            pending.append(process_day(states,daily,periods))
        if len(pending)>=7000:
            flush()
    if pending:
        flush()
    save(con,'SELECT * FROM events ORDER BY security_id,day',out)


def build_dataset(settings, frame_path, audit_path):
    from .financial_exploration_panel import build_panel
    spec,release,reader,core,parts,cells,_=inputs(settings)
    frame=read(frame_path)
    audit=read(audit_path)
    if audit['dependencies']['frame']!=file_reference(settings,frame_path):
        raise ValueError('独立样本不属于本分母')
    if frame['dependencies']['protocol']!=sha256(PLAN) or spec['time']['max_report_age_days']!=MAX_REPORT_AGE:
        raise ValueError('探索协议或过期定义变动')
    deps=dict(frame=file_reference(settings,frame_path),audit=file_reference(settings,audit_path),core=release['core'],strict_mart=release['mart'],
              policy=sha256(PLAN),implementation={n:sha256(Path(__file__).with_name(n)) for n in
                ('financial_exploration_dataset.py','financial_factors.py')})
    version=fingerprint(deps)
    root=settings.core/'financial_exploratory_v1'/version
    root.mkdir(parents=True,exist_ok=True)
    manifest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if not manifest.exists():
            run=root/('run-'+uuid.uuid4().hex)
            run.mkdir()
            paths={n:run/(n+'.parquet') for n in ('inventory','field_events','factor_events')}
            with duckdb.connect(config={'threads':2,'memory_limit':'3GB'}) as con:
                con.execute("SET TimeZone='Asia/Shanghai'")
                calibration=controls(con,parts,cells,spec)
                from .financial_factors import REQUIRED
                stats,query=inventory(con,reader.file(frame['outputs']['issuer_metadata']),REQUIRED,spec['cutoff'])
                save(con,query,paths['inventory'])
                query=facts_query(con,reader.file(core['field_journal']),calibration,spec['cutoff'],sample_holds(con,reader,audit,spec))
                save(con,query,paths['field_events'])
                make_events(con,paths['field_events'],paths['factor_events'],spec)
            json_new(manifest,dict(kind='financial_exploratory_core_v1',dependencies=deps,research_ready=False,
                uses=['archive_quality','supplier_historical_exploration','filing_based_history'],
                supplier_context='calibrated ordinary statement template; consolidated PRC CAS, CNY yuan; flows YTD, balances instant',
                time_evidence=dict(supplier='reported date with one-calendar-day embargo',official='v3 proof and confirmed_on',
                                   archived='retrieved_at plus pinned supplier version',contemporaneous=False),
                live_eligible=False,prospective_records=0,calibration=list(calibration.values()),inventory=stats,
                outputs={n:file_reference(settings,p) for n,p in paths.items()}))
    return build_panel(settings,manifest,frame,release,spec)


def field_query(settings, dataset, security, period, field, at):
    if field not in FIELDS:
        raise ValueError('未知探索字段')
    stamp=pd.Timestamp(at)
    if stamp.tzinfo is None:
        raise ValueError('决策时间必须有时区')
    reader=FrozenReader(settings)
    mart=read(dataset)
    if mart.get('kind')!='financial_exploratory_mart_v1' or dataset.parent.name!=fingerprint(mart['dependencies']):
        raise ValueError('探索 Mart 引用不符')
    core=reader.json(mart['dependencies']['core'])
    frame=reader.json(core['dependencies']['frame'])
    local_day=stamp.tz_convert('Asia/Shanghai').date()
    if local_day>date.fromisoformat(read(PLAN)['cutoff']):
        raise ValueError('查询日期越过发布截止日')
    with duckdb.connect() as con:
        con.execute("SET TimeZone='UTC'")
        ids=con.execute('SELECT DISTINCT security_id FROM read_parquet(?) WHERE stock_code=? OR security_id=?',
             [str(reader.file(frame['outputs']['issuer_metadata'])),security,security]).fetchall()
        if len(ids)!=1:
            raise ValueError('证券身份有歧义或未知')
        sid=ids[0][0]
        cur=con.execute('SELECT * REPLACE(retrieved_at::VARCHAR AS retrieved_at) FROM read_parquet(?) '
             'WHERE security_id=? AND report_period=? AND field=? '
             'AND day<? ORDER BY day',[str(reader.file(core['outputs']['field_events'])),sid,period,field,local_day])
        cols=[c[0] for c in cur.description]
        timeline=[]
        states={k:FinancialState(fields=FIELDS) for k in ('supplier','tiered')}
        periods={period:pd.Period(period,freq='Q')}
        for item in cur.fetchall():
            d=dict(zip(cols,item))
            row=(sid,period,d['day'],field,d['native_value'],d['supplier_versions'] is not None,d['bad_date'],
                d['balance_ok'],d['same_day_conflict'],d['partial'],d['supported'],d['field_guard'],
                d['strict_status'],d['strict_value'],d['strict_proof'])
            process_day(states,[row],periods)
            d['supplier_date']=d['day'] if d['supplier_versions'] else None
            d['official_disclosure_date']=d['day'] if d['strict_status']=='valid' else None
            d['actual_historical_receipt']=False
            d['assumed_usable_from']=(pd.Timestamp(d['day'],tz='Asia/Shanghai')+pd.Timedelta(days=1)).isoformat()
            d['strict_proof']=json.loads(d['strict_proof']) if d['strict_proof'] else None
            for name,state in states.items():
                d[name+'_asof']=state.periods[periods[period]][field]
            timeline.append(d)
    return dict(security_id=sid,decision_at=stamp.isoformat(),period=period,field=field,history=timeline)
