"""日频三层研究发布。只从冻结原始候选投影同日或已公开输入。"""
from pathlib import Path

import duckdb

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_sector_release import controls_calendar, open_release, register_base, register_panel
from .csmar_sector_statements import PROTOCOL as SECTOR_POLICY
from .infra.artifacts import json_new, utc_now
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .published_experiments import research_sources
from .style_finance import FOUR, FROZEN, NAMESPACE, PROTOCOL, REF, SECTOR

PINS = PROJECT_ROOT/'config/style_release_v1.json'
FEATURES = ('size','bp','ep','parent_roe_ttm','revenue_yoy','leverage','cash_profit','roa_ttm')
PRIMARY = FEATURES[:-1]
KEY = 'security_id,stock_code,trade_date'
ORDER = 'trade_date,stock_code,security_id'
MOM = ('mom_5','mom_10','mom_20')


def save(con,query,path):
    con.execute(f'COPY ({query}) TO ? (FORMAT PARQUET,COMPRESSION ZSTD)',[str(path)])


def standardize(con, raw, out, features=FEATURES):
    """截尾与等权总体矩均限定同一日期、当时合格且有限的股票。"""
    con.read_parquet(str(raw)).create_view('raw_values',replace=True)
    records = []
    for col in features:
        records.extend([f'count({col}) AS n_{col}',f'quantile_cont({col},0.01) AS lo_{col}',
                        f'quantile_cont({col},0.99) AS hi_{col}'])
    con.execute('CREATE TEMP TABLE bounds AS SELECT trade_date,count(*) pool_n,'+','.join(records)+
                ' FROM raw_values WHERE price_volume_valid GROUP BY trade_date')
    clipped = [f'CASE WHEN r.{f} IS NOT NULL AND r.price_volume_valid THEN greatest(b.lo_{f},least(b.hi_{f},r.{f})) END w_{f}' for f in features]
    con.execute(f"CREATE TEMP VIEW clipped AS SELECT r.{KEY.replace(',',',r.')},b.pool_n,{','.join(clipped)} FROM raw_values r LEFT JOIN bounds b USING(trade_date)")
    moments = ','.join(f'avg(w_{f}) mean_{f},stddev_pop(w_{f}) sd_{f}' for f in features)
    # 量价集合为空的日期也有参数行，计数为0，无法估计的阈值保持NULL。
    con.execute(f"""CREATE TEMP TABLE parameters AS SELECT d.trade_date,coalesce(b.pool_n,0) AS pool_n,
        {','.join(f'coalesce(n_{f},0) n_{f},lo_{f},hi_{f}' for f in features)},d.* EXCLUDE(trade_date)
        FROM (SELECT trade_date,{moments} FROM clipped GROUP BY trade_date) d LEFT JOIN bounds b USING(trade_date)""")
    save(con,'FROM parameters ORDER BY trade_date',out/'parameters.parquet')
    z = ','.join(f'CASE WHEN n_{f}>=100 AND sd_{f}>0 THEN (w_{f}-mean_{f})/sd_{f} END AS {f}' for f in features)
    save(con,f'SELECT {KEY},{z} FROM clipped JOIN parameters USING(trade_date) ORDER BY {ORDER}',out/'style_exposures.parquet')


def coverage(con, out):
    defs = {f:f'{f} IS NOT NULL' for f in FEATURES}
    defs.update(value_both='bp IS NOT NULL AND ep IS NOT NULL',seven_complete=' AND '.join(f+' IS NOT NULL' for f in PRIMARY),
                financial_four=' AND '.join(f+' IS NOT NULL' for f in FOUR))
    dims = ['stage','kind','share_class']
    aggregations = ','.join('count_if('+expr+') AS '+f for f,expr in defs.items())
    query = f"""WITH pool AS (
        SELECT 'all' AS denominator, * FROM raw_values UNION ALL
        SELECT 'price_volume' AS denominator,* FROM raw_values WHERE price_volume_valid)
        SELECT denominator,stage,kind,share_class,grouping_id({','.join(dims)}) AS grouping_mask,
        count(*) AS rows,{aggregations} FROM pool GROUP BY GROUPING SETS (
        (denominator),(denominator,stage),(denominator,kind),(denominator,share_class),
        (denominator,stage,kind,share_class))"""
    save(con,query,out/'coverage.parquet')
    reasons = ' UNION ALL '.join(f"SELECT '{f}' feature,{f}_reason reason,price_volume_valid,count(*) AS rows FROM raw_values GROUP BY 2,3" for f in FEATURES)
    save(con,reasons,out/'reasons.parquet')


def month_panel(settings, study, history, month, base, sector, states, capital, witnesses, out):
    with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as con:
        register_base(con,{month:base},sector['classes'],controls_calendar(read(SECTOR_POLICY)))
        register_panel(con,sector['states'])
        con.read_parquet(states,union_by_name=True).create_view('finance')
        con.read_parquet(str(witnesses)).create_view('market_witness')
        con.read_parquet(str(capital)).create_view('capital_snapshot')
        mart=study.reader.json(study.marts[month])
        con.read_parquet(str(study.reader.file(mart['partition']))).project(KEY+','+','.join(MOM)).create_view('mart_projection')
        con.execute('CREATE TEMP TABLE momentum AS SELECT row_number() over() AS mart_ordinal,* FROM mart_projection')
        plain=study.reader.partition(history['monthly'][month]['base_core'],'daily_prices')
        con.read_parquet(str(plain)).project('stock_code,trade_date,close').create_view('plain')
        old = []
        for name,col in FOUR.items():
            expr = f'b.new_{col}'
            if name=='leverage':
                expr = f'CASE WHEN a.assets<=0 OR a.liabilities<0 THEN NULL ELSE {expr} END'
            old.extend([f'{expr} AS {name}',f'b.{col} baseline_{name}',f'b.{col}_day AS {name}_public_day',
                        f"CASE WHEN '{name}'='leverage' AND (a.assets<=0 OR a.liabilities<0) THEN 'unsafe_balance_sign' WHEN b.{col}_action!='inherit' THEN b.{col}_action ELSE b.{col}_status END AS {name}_reason"])
        con.execute(f"""CREATE TEMP TABLE inputs AS SELECT b.security_id,b.stock_code,b.trade_date,b.feature_available_at,
            b.earliest_decision_at,b.stage,b.price_volume_valid,b.state_day,b.report_period,b.first_disclosure,
            b.report_age_days,b.kind,b.epoch,b.revised_term_visible,b.revised_dependency,
            {','.join(old)},a.* EXCLUDE(security_id,state_day,parent_roe_ttm,roe_reason),
            a.parent_roe_ttm,a.roe_reason AS parent_roe_ttm_reason,
            c.total_a_shares,c.total_shares,c.preferred_shares,c.retrieved_at AS shares_retrieved_at,
            c.mixed_share_classes,c.missing_reason AS reference_reason,p.close AS plain_close,c.close AS reference_close,
            c.available_at AS shares_received_historically,c.pit_verified AS reference_pit_verified,
            w.doc,w.public_day AS share_public_day,w.source_sha,w.scope,w.single_common,
            w.equity_period,w.equity_digest,w.equity_proof,w.nonordinary_ttm_distribution_verified,
            w.status='event_verified_reconstruction' AND isfinite(p.close) AND p.close>0 AND p.close=c.close AS quote_shares_ok,
            CASE WHEN w.scope IS NOT NULL THEN w.scope WHEN c.mixed_share_classes THEN 'mixed_reference_only'
                 WHEN c.total_a_shares>0 THEN 'rights_unverified' ELSE 'unknown' END AS share_class
            FROM sector_panel b LEFT JOIN finance a USING(security_id,state_day)
            LEFT JOIN capital_snapshot c USING(security_id,stock_code,trade_date)
            LEFT JOIN plain p USING(stock_code,trade_date) LEFT JOIN market_witness w USING(stock_code,trade_date)""")
        con.execute("""CREATE TEMP VIEW amounts AS SELECT *,
            CASE WHEN quote_shares_ok THEN total_a_shares*plain_close END AS m_a,
            CASE WHEN quote_shares_ok AND single_common THEN total_shares*plain_close END AS m_q,
            CASE WHEN single_common AND report_period=equity_period::DATE AND
                (other_equity=0 OR other_equity IS NULL) AND
                sha256(cast(cast(round(parent_equity,-2) AS BIGINT) AS VARCHAR))=equity_digest THEN parent_equity END AS book_common,
            CASE WHEN nonordinary_ttm_distribution_verified THEN parent_profit_ttm END AS profit_common,
            CASE WHEN quote_shares_ok THEN trade_date::DATE END AS share_verified_for,
            CASE WHEN plain_close>0 THEN trade_date::DATE END AS price_day
            FROM inputs""")
        save(con,f"""SELECT *,ln(m_a) AS size,
            CASE WHEN book_common>0 AND m_q>0 THEN book_common/m_q END AS bp,
            CASE WHEN m_q>0 THEN profit_common/m_q END AS ep,
            CASE WHEN m_a>0 THEN 'event_verified_reconstruction' WHEN plain_close IS NULL THEN 'missing_unadjusted_quote'
                ELSE 'no_dated_share_witness' END AS size_reason,
            CASE WHEN m_q IS NULL THEN 'ordinary_share_scope_or_share_clock_unverified'
                 WHEN book_common IS NULL THEN 'ordinary_equity_evidence_missing' WHEN book_common<=0 THEN 'nonpositive_book_equity'
                 ELSE 'dated_ordinary_equity_and_shares' END AS bp_reason,
            CASE WHEN m_q IS NULL THEN 'ordinary_share_scope_or_share_clock_unverified' WHEN profit_common IS NULL
                THEN 'ordinary_ttm_distribution_unverified' ELSE 'dated_ordinary_profit_and_shares' END AS ep_reason,
            prior_revenue<0 AS negative_growth_base,consolidated_profit_ytd>0 AND abs(cash_profit)>100 AS cash_ratio_magnitude_gt_100
            FROM amounts ORDER BY {ORDER}""",out/'raw_characteristics.parquet')
        standardize(con,out/'raw_characteristics.parquet',out)
        names = ','.join(FEATURES)
        flags = ','.join(f'({f} IS NOT NULL)::UTINYINT AS has_{f}' for f in PRIMARY)
        save(con,f'SELECT {KEY},mart_ordinal,feature_available_at,earliest_decision_at,stage,price_volume_valid,{",".join(MOM)},{names},{flags} FROM raw_values JOIN momentum USING({KEY}) ORDER BY mart_ordinal',out/'model_features.parquet')
        con.read_parquet(str(out/'model_features.parquet')).create_view('features')
        # 键和行序要逐行相同。SQL比较中NULL与NULL视为相同。
        for name,source in [('raw_values','frozen_base'),('features','mart_projection')]:
            unequal=con.execute(f"""WITH a AS (SELECT row_number() over() ord,{KEY} FROM {name}),
                 b AS (SELECT row_number() over() ord,{KEY} FROM {source})
                 SELECT count(*) FROM a FULL JOIN b USING(ord) WHERE a.security_id IS DISTINCT FROM b.security_id
                 OR a.stock_code IS DISTINCT FROM b.stock_code OR a.trade_date IS DISTINCT FROM b.trade_date""").fetchall()[0][0]
            if unequal:
                raise ValueError('candidate set or ordering changed: '+name)
        coverage(con,out)
        stats=con.execute("""SELECT count(*) AS rows,count(distinct(security_id,trade_date)) AS unique_keys,
            count_if(price_volume_valid) price_valid,count_if(parent_roe_ttm IS NOT NULL AND
            (report_age_days NOT BETWEEN 0 AND 250 OR parent_public_day::DATE>=trade_date::DATE)) AS future_or_stale,
            count_if(m_a IS NOT NULL AND (quote_shares_ok IS DISTINCT FROM true OR share_public_day::DATE>=trade_date::DATE)) AS bad_share_clock,
            count_if(reference_close IS NOT NULL AND plain_close IS DISTINCT FROM reference_close) AS different_plain,
            count_if(assets<=0 OR liabilities<0) AS invalid_balance_sign,
            """+','.join(f'count_if({f} IS DISTINCT FROM baseline_{f}) AS changes_{f}' for f in FOUR)+
            ' FROM raw_values').df().iloc[0].to_dict()
        stats={k:int(v) if v is not None else 0 for k,v in stats.items()}
        if stats['rows']!=stats['unique_keys'] or stats['future_or_stale'] or stats['bad_share_clock']:
            raise ValueError('invalid rows, financial clock or corporate action date')
    names=('raw_characteristics','model_features','style_exposures','parameters','coverage','reasons')
    return {k:out/(k+'.parquet') for k in names},stats


def build(settings):
    pins=read(PINS)
    study=DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison'])
    r=study.reader
    deps=dict(protocol=sha256(PROTOCOL),finance=pins['finance'],market=pins['market'],sector=read(SECTOR)['supplement'],
              four=read(FROZEN)['panel'],reference=read(REF)['dataset'],quantity=study.sources,engine=sha256(Path(__file__)))
    refs=r.json(deps['reference'])
    fin=r.json(pins['finance'])
    market=r.json(pins['market'])
    if any(v['dependencies']['protocol']!=deps['protocol'] for v in (fin,market)):
        raise ValueError('source protocol mismatch')
    states=[str(r.file(r.json(item)['outputs']['states'])) for item in fin['shards']]
    witnesses=r.file(market['outputs']['witnesses'])
    _,months,sector=open_release(settings)
    history=r.json(study.plan.inputs['acceptance'])
    root=settings.mart/NAMESPACE/'panel'/fingerprint(deps)
    with exclusive_file_lock(settings.state/'style-panel-v1.lock'):
        parts={}
        totals={}
        for m,base in months.items():
            folder=root/'months'/m
            d=dict(run=fingerprint(deps),month=m,mart=study.marts[m],capital=refs['outputs']['capital_'+m])
            part=checkpoint(settings,r,folder,d,lambda out:month_panel(settings,study,history,m,base,sector,states,
                            r.file(d['capital']),witnesses,out))
            parts[m]=file_reference(settings,folder/'manifest.json')
            for k,v in part['statistics'].items():
                if k!='seconds':
                    totals[k]=totals.get(k,0)+v
            if m.endswith('-01'):
                print('panel',m,flush=True)
        if len(parts)!=70 or totals['rows']!=read(PROTOCOL)['expected_rows']:
            raise ValueError('frozen denominator mismatch')
        path=root/'manifest.json'
        if not path.exists():
            json_new(path,dict(kind=NAMESPACE,dependencies=deps,months=parts,statistics=totals,created_at=utc_now(),
                               research_ready=False,prospective=False))
        if read(path)['months']!=parts:
            raise ValueError('monthly refs changed')
    return file_reference(settings,path)
