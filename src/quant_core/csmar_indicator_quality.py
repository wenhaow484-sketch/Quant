"""冻结候选、来源状态、训练段逐日配对相关；本模块不读取标签。"""
from itertools import combinations
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import GROSS, PANEL, POLICY, checkpoint, registered
from .factor_registry import factor_record
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

QUALITY = 'csmar_indicator_history_quality_v2'
OK = ('direct_supplier_no_observed_revision','reconstructed_from_dated_inputs')


def panel_inputs(settings):
    lib,deps = registered(settings)
    lib.__exit__(None,None,None)
    reader = FrozenReader(settings)
    key = fingerprint(deps)
    path = settings.mart/PANEL/key/'manifest.json'
    manifest = read(path)
    if manifest['kind']!=PANEL or manifest['dependencies']!=deps or manifest['id']!=key:
        raise ValueError('面板版本与输入契约冲突')
    pilot = reader.json(manifest['pilot'])
    if not pilot['statistics']['comparisons']:
        raise ValueError('缺少跨季验收')
    months = {m:str(reader.file(reader.json(ref)['outputs']['panel'])) for m,ref in manifest['months'].items()}
    shards = [reader.json(ref) for ref in manifest['shards']]
    partitions = {name:[str(reader.file(sh['outputs'][name])) for sh in shards] for name in ('states','terms','native')}
    return reader,path,manifest,months,partitions


def pair_day(frame, columns, pairs, minimum):
    """Pandas 按每一对的共同有限值重新排名，配对数使用相同的掩码。"""
    matrix = frame[columns].replace([np.inf,-np.inf],np.nan)
    correlations = matrix.corr(method='spearman',min_periods=minimum).to_numpy()
    finite = matrix.notna().to_numpy(dtype=np.int32)
    counts = finite.T @ finite
    return [(columns[i],columns[j],int(counts[i,j]),correlations[i,j]) for i,j in pairs]


def sql_output(con,sql,path):
    con.execute('COPY ('+sql+') TO ? (FORMAT PARQUET, COMPRESSION ZSTD)',[str(path)])
    return path


def reason_type(reason):
    if reason in OK:
        return 'usable'
    if reason in ('zero_or_disallowed_negative_denominator','negative_numerator_outside_source_definition'):
        return 'formula_domain'
    if reason=='stale_report':
        return 'report_age'
    if reason in ('dependency_not_yet_disclosed','missing_actual_dependency_date','no_quarter_disclosed_by_decision'):
        return 'unavailable_disclosure_or_prehistory'
    if reason in ('missing_final_value','missing_periodic_source_or_IPO_only','missing_or_conflicting_statement_scope'):
        return 'source_null_or_scope_unresolved'
    if reason in ('ambiguous_or_absent_frozen_identity','outside_frozen_identity_observation_span'):
        return 'identity'
    return 'retrospective_evidence_hold'


def coverage(con,months,parts,cols,primary,directory):
    con.read_parquet(list(months.values()),union_by_name=True).create_view('panels')
    con.read_parquet(parts['states'],union_by_name=True).create_view('states')
    con.execute("""CREATE TEMP TABLE weights AS SELECT strftime(trade_date,'%Y-%m') AS month,stage,
        security_id,state_day,count(*) n,count(*) FILTER(WHERE price_volume_valid) pv
        FROM panels GROUP BY ALL""")
    attr = ','.join(f's.{c}_status,s.{c}_day' for c in cols)
    con.execute(f'''CREATE TEMP TABLE weighted AS SELECT w.*,s.period,s.first_disclosure,{attr}
        FROM weights w JOIN states s ON s.security_id=w.security_id AND s.starts=w.state_day''')
    con.execute('CREATE TEMP TABLE cells AS SELECT * FROM weighted UNPIVOT INCLUDE NULLS '
                '((status,public_day) FOR indicator IN ('+','.join(
                    f"({c}_status,{c}_day) AS {c}" for c in cols)+'))')
    outputs = {}
    def save(name,sql):
        outputs[name]=sql_output(con,sql,directory/(name+'.parquet'))
    save('coverage',"""SELECT coalesce(month,'all') AS month,stage,indicator,sum(n)::BIGINT candidates,
        sum(pv)::BIGINT price_volume_valid,sum(IF(public_day IS NOT NULL,n,0))::BIGINT valid,
        sum(IF(status='direct_supplier_no_observed_revision',n,0))::BIGINT direct,
        sum(IF(status='reconstructed_from_dated_inputs',n,0))::BIGINT reconstructed,
        count(distinct security_id) filter(where public_day is not null) valid_issuers,
        count(distinct (security_id,period,first_disclosure)) filter(where public_day is not null) report_disclosures,
        count(distinct (security_id,public_day)) filter(where public_day is not null) last_supporting_disclosures,
        count(distinct period) filter(where public_day is not null) report_periods
        FROM cells GROUP BY GROUPING SETS ((month,stage,indicator),(stage,indicator))""")
    save('reasons',"""SELECT coalesce(month,'all') AS month,stage,indicator,status,sum(n)::BIGINT security_days
        FROM cells GROUP BY GROUPING SETS ((month,stage,indicator,status),(stage,indicator,status))""")
    save('report_mix',"""SELECT coalesce(month,'all') AS month,stage,indicator,period,sum(n)::BIGINT valid
        FROM cells WHERE public_day IS NOT NULL GROUP BY GROUPING SETS
        ((month,stage,indicator,period),(stage,indicator,period))""")
    groups = {'any':' OR '.join(c+' IS NOT NULL' for c in cols),
              'primary':' AND '.join(c+' IS NOT NULL' for c in primary),
              'complete':' AND '.join(c+' IS NOT NULL' for c in cols)}
    indicators = {c:c+' IS NOT NULL' for c in cols}
    counts = ','.join('count(*) filter(where '+expr+') AS "'+name+'"'
                      for name,expr in (groups|indicators).items())
    con.execute(f'''CREATE TEMP TABLE daily AS SELECT trade_date,stage, count(*) candidates,
        count(*) FILTER(WHERE price_volume_valid) price_volume_valid,{counts} FROM panels GROUP BY 1,2''')
    save('daily_coverage','SELECT * FROM daily ORDER BY trade_date,stage')
    months_sql = "SELECT *,strftime(trade_date,'%Y-%m') AS month FROM daily"
    con.execute('CREATE TEMP VIEW rates AS UNPIVOT ('+months_sql+') ON '+','.join('"'+k+'"' for k in groups|indicators)+
                ' INTO NAME indicator VALUE n')
    save('coverage_rates',"""SELECT coalesce(month,'all') AS month,stage,indicator,sum(n)::BIGINT valid,
        sum(candidates)::BIGINT candidates,avg(n/candidates) mean_daily_coverage,
        quantile_cont(n/candidates,0.1) p10_daily_coverage,min(n/candidates) min_daily_coverage
        FROM rates GROUP BY GROUPING SETS ((month,stage,indicator),(stage,indicator))""")
    save('gross_rule_impact',f"""SELECT coalesce(w.month,'all') AS month, w.stage, sum(w.n)::BIGINT candidates,
        sum(IF(s.gross_v1 IS DISTINCT FROM s.{GROSS},w.n,0))::BIGINT value_changed,
        sum(IF(s.gross_v1_status!=s.{GROSS}_status,w.n,0))::BIGINT status_changed,
        count(distinct (w.security_id,s.period)) filter(where s.gross_v1_status!=s.{GROSS}_status) status_issuer_periods
        FROM weights w JOIN states s ON w.security_id=s.security_id AND w.state_day=s.starts
        GROUP BY GROUPING SETS ((w.month,w.stage),(w.stage))""")
    check = con.execute("""SELECT count(*) FROM (SELECT month,stage,indicator,sum(n) n,
          sum(case when status in ('direct_supplier_no_observed_revision','reconstructed_from_dated_inputs')
          then n else 0 end) valid,sum(IF(public_day IS NOT NULL,n,0)) dated FROM cells GROUP BY ALL)
          WHERE valid!=dated""").fetchall()[0][0]
    if check or con.execute('SELECT sum(n) FROM weights').fetchall()!=con.execute('SELECT sum(candidates) FROM daily').fetchall():
        raise ValueError('来源或分母对账失败')
    statuses = [r[0] for r in con.execute('SELECT DISTINCT status FROM cells').fetchall()]
    types = directory/'reasons.json'
    json_new(types,{s:reason_type(s) for s in statuses})
    return outputs | {'reason_types':types}


def source_checks(settings,out):
    lib,_ = registered(settings)
    with lib:
        con=lib.con
        gross = con.execute("""SELECT sign(try_cast(i.B001101000 AS DOUBLE)),count(*),count(g.F053301B)
            FROM FS_Comins i JOIN FI_T5 g USING(Stkcd,Accper,Typrep) WHERE Typrep='A' AND Source='0'
            AND Accper BETWEEN '2018-03-31' AND '2026-09-30' GROUP BY 1""").fetchall()
        guard = {}
        for table in sorted({k.split('.')[1] for k in lib.specs}):
            guard[table] = con.execute(f"""SELECT count(*),count(*) filter(where b.Stkcd is null)
                FROM (SELECT DISTINCT Stkcd,Accper FROM {table} WHERE Source='0' AND Typrep='A'
                AND Accper BETWEEN '2018-03-31' AND '2026-09-30') a LEFT JOIN
                (SELECT DISTINCT Stkcd,Accper FROM FI_T1 WHERE Source='0' AND Typrep='A') b USING(Stkcd,Accper)""").fetchall()[0]
        evidence = {}
        for sid in lib.specs:
            v=lib.catalog[sid]
            evidence[sid]={k:v[k] for k in ('source_table','field','source_definitions','manual_refs','printed_types')}
            evidence[sid]['prior_registry_status']=factor_record(sid,financial_library=lib)['data_status']
            evidence[sid]['v2_recipe']=lib.specs[sid]
        json_new(out,dict(gross_by_sign=gross,periodic_fi_t1_extra_missing=guard,dictionaries=evidence,
                          through=str(lib.through),scope='all exported consolidated regular FI report keys, including unmatched historical identities'))
    return out


def compare_one_day(con,reader,panel):
    acceptance = reader.json(panel['dependencies']['legacy_acceptance'])
    legacy = reader.file(acceptance['outputs']['bounded_signal'])
    policy = read(POLICY)
    from .config import PROJECT_ROOT
    original = read(PROJECT_ROOT/policy['terms_from'])
    ids = {s['id'] for s in original['candidates']}
    fields = [s['id'].split('.')[-1] for s in policy['candidates'] if s['id'] in ids]
    # F053301B 用同一期 v1 对照列，独立统计新分母规则的影响。
    tuples = ','.join('('+ (c if c!=GROSS else 'gross_v1')+','+
                      (c if c!=GROSS else 'gross_v1')+'_status) AS '+c for c in fields)
    con.execute("""CREATE TEMP TABLE real_check AS SELECT * FROM
        (SELECT s.* FROM panels p JOIN states s ON p.security_id=s.security_id AND p.state_day=s.starts
        WHERE p.trade_date=DATE '2024-05-06') UNPIVOT INCLUDE NULLS ((val,why) FOR field IN ("""+tuples+'))')
    marks=','.join('?' for _ in fields)
    count,errors=con.execute(f"""SELECT count(*),count(*) FILTER(WHERE a.security_id IS NULL OR b.security_id IS NULL
        OR a.period::DATE IS DISTINCT FROM b.report_period OR a.val IS DISTINCT FROM b.value
        OR (CASE WHEN a.val IS NULL THEN a.why END) IS DISTINCT FROM b.reason)
        FROM real_check a FULL JOIN (SELECT *,split_part(indicator_id,'.',3) field
        FROM read_parquet(?) WHERE split_part(indicator_id,'.',3) IN ({marks})) b USING(security_id,field)""",
        [str(legacy),*fields]).fetchall()[0]
    if errors or not count:
        raise ValueError(f'原单日冻结验收不一致 {errors}/{count}')
    return count


def quality(settings):
    reader,path,panel,months,parts = panel_inputs(settings)
    policy = read(POLICY)
    cols = panel['columns']
    primary = [s['id'].split('.')[-1] for s in policy['candidates'] if s['role']=='primary']
    deps = dict(panel=file_reference(settings,path),implementation=sha256(Path(__file__)))
    directory = settings.reports/QUALITY/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':4,'memory_limit':'2200MB','temp_directory':str(out/'spill')}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            outputs = coverage(con,months,parts,cols,primary,out)
            compared = compare_one_day(con,reader,panel)
            pairs = list(combinations(range(len(cols)),2))
            corr = []
            for m,part in months.items():
                data = con.execute('SELECT trade_date,'+','.join(cols)+
                    " FROM read_parquet(?) WHERE stage='train' AND price_volume_valid",[part]).df()
                for day,g in data.groupby('trade_date',sort=True):
                    corr.extend((day,*v) for v in pair_day(g,cols,pairs,policy['evaluation']['min_pairs']))
            frame=pd.DataFrame(corr,columns=['trade_date','left_id','right_id','pairs','spearman'])
            outputs['redundancy_daily']=out/'redundancy_daily.parquet'
            parquet_new(frame,outputs['redundancy_daily'])
            con.register('corr_daily',frame)
            outputs['redundancy']=sql_output(con,"""SELECT left_id,right_id,count(*) AS days,count(spearman) valid_days,
                avg(spearman) mean_daily_spearman,median(spearman) median_daily_spearman,
                sum(pairs)::BIGINT pairs,min(pairs) min_pairs FROM corr_daily GROUP BY 1,2""",out/'redundancy.parquet')
            totals=con.execute('SELECT sum(candidates)::BIGINT,sum(price_volume_valid)::BIGINT FROM daily').fetchall()[0]
        outputs['source_checks']=source_checks(settings,out/'source_checks.json')
        return outputs,dict(candidate_days=totals[0],price_volume_valid=totals[1],months=len(months),
                            indicators=len(cols),matched_v1_signal_cells=compared)
    with exclusive_file_lock(settings.state/(QUALITY+'.lock')):
        checkpoint(settings,reader,directory,deps,produce)
    return directory/'manifest.json'
