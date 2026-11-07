"""对完整冻结信号逐月作历史连接，另存严格版及四天延迟对照。此模块不读标签。"""
from pathlib import Path
import uuid

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .financial_collection import HistoricalScope
from .financial_exploration import PAIR
from .financial_exploration_dataset import save
from .financial_factors import MAX_REPORT_AGE
from .financial_filing_subjects import read
from .financial_mart import read_mart
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


def panel_sql(dates, age):
    clocks=('train_start','validation_start','diagnostic_start','diagnostic_end')
    stages=' '.join(f"WHEN a.earliest_decision_at >= TIMESTAMPTZ '{dates[start]}' "
        f"AND a.earliest_decision_at < TIMESTAMPTZ '{dates[end]}' THEN '{name}'"
        for name,start,end in zip(('train','validation','diagnostic'),clocks,clocks[1:]))
    columns=['a.security_id','a.stock_code','a.trade_date','a.feature_available_at','a.earliest_decision_at',
             f"CASE {stages} ELSE 'outside' END AS stage",
             '(a.entry_candidate AND a.features_valid AND a.feature_available_at<a.earliest_decision_at) IS TRUE AS price_volume_valid',
             'e.day AS event_day','d.day AS delayed_event_day','s.usable_from AS strict_usable_from',
             'e.report_period','d.report_period AS delayed_report_period','s.report_period AS strict_report_period',
             'a.feature_available_at::DATE - e.report_end::DATE AS report_age_days',
             "coalesce(m.industry,'unknown') AS snapshot_industry","coalesce(m.stratum,'unknown') AS sampling_stratum"]
    for prefix,alias,src in [('tiered','e','tiered'),('supplier','e','supplier'),('delay4','d','supplier'),('strict','s',None)]:
        for label,factor in zip(('profit','cash'),PAIR):
            key=prefix+'_'+label
            source=alias+'.'+(src+'_'+label if src else factor)
            expired=f'(a.feature_available_at::DATE-{alias}.report_end::DATE)>{int(age)}'
            columns.append(f'CASE WHEN {expired} THEN NULL ELSE {source} END AS {key}')
            columns.append(f"CASE WHEN {expired} AND {source}_status='valid' THEN 'stale_report' "
                           f"ELSE coalesce({source}_status,'no_disclosure') END AS {key}_status")
            if prefix=='tiered':
                columns.append(f"CASE WHEN {expired} OR {source} IS NULL THEN 'blocked' ELSE {source}_tier END AS {key}_tier")
    return ('SELECT '+','.join(columns)+''' FROM anchor a LEFT JOIN meta m ON a.stock_code=m.stock_code
        ASOF LEFT JOIN events e ON a.security_id=e.security_id AND a.feature_available_at>=e.normal_at
        ASOF LEFT JOIN events d ON a.security_id=d.security_id AND a.feature_available_at>=d.delayed_at
        ASOF LEFT JOIN strict s ON a.security_id=s.security_id AND a.feature_available_at>=s.usable_from
        ORDER BY a.trade_date,a.security_id''')


COUNTS={'original_rows':'count(*)','price_volume_valid':'count_if(price_volume_valid)',
        'distinct_issuers':'count(distinct security_id)',
        'tiered_joint_issuers':'count(distinct security_id) FILTER(WHERE tiered_profit IS NOT NULL AND tiered_cash IS NOT NULL)'}
for channel in ('supplier','tiered','strict','delay4'):
    for label in ('profit','cash'):
        COUNTS[channel+'_'+label]=f'count({channel}_{label})'
    both=f'{channel}_profit IS NOT NULL AND {channel}_cash IS NOT NULL'
    COUNTS[channel+'_joint']=f'count_if({both})'
    COUNTS[channel+'_joint_price_volume']=f'count_if({both} AND price_volume_valid)'
for grade in ('filing_verified','supplier_exploratory','blocked'):
    for label in ('profit','cash'):
        COUNTS[label+'_'+grade]=f"count_if(tiered_{label}_tier='{grade}')"
COUNTS['joint_filing_verified']="count_if(tiered_profit_tier='filing_verified' AND tiered_cash_tier='filing_verified')"


def grouped(con, folder, months):
    con.read_parquet([str(p) for p in months]).create_view('panel')
    counts=','.join(f'{v} AS {k}' for k,v in COUNTS.items())
    outputs={}
    def publish(name,sql):
        outputs[name]=folder/(name+'.parquet')
        save(con,sql,outputs[name])
        con.fetchall()
    date_month="strftime(trade_date,'%Y-%m') AS month"
    publish('daily',f'SELECT {date_month},trade_date,{counts} FROM panel GROUP BY ALL ORDER BY 2')
    con.read_parquet(str(outputs['daily'])).create_view('daily')
    # 独立公司数按月重新去重，日覆盖的 P10 以每个交易日为一个观测。
    rates=','.join(f'{fn}({field}::DOUBLE/nullif(original_rows,0){tail}) AS {field}_{suffix}'
        for field in ('tiered_joint','supplier_joint','supplier_profit','supplier_cash','strict_joint')
        for fn,tail,suffix in [('avg','','daily_mean'),('quantile_cont',',0.1','daily_p10'),('min','','daily_min')])
    publish('monthly',f'''WITH totals AS (SELECT {date_month},{counts} FROM panel GROUP BY ALL),
         day_rates AS (SELECT month,count(*) AS trading_days,{rates} FROM daily GROUP BY month)
         SELECT * FROM totals JOIN day_rates USING(month) ORDER BY month''')
    publish('by_stage',f'SELECT stage,{counts} FROM panel GROUP BY stage')
    publish('by_industry',f"SELECT {date_month},year(trade_date) AS year,snapshot_industry,sampling_stratum,{counts} FROM panel GROUP BY ALL")
    reasons=' UNION ALL '.join(f"SELECT {date_month},'{prefix}' AS channel,'{label}' AS factor,"
        f"{prefix}_{label}_status AS reason,count(*) AS rows FROM panel GROUP BY ALL"
        for prefix in ('tiered','supplier','strict','delay4') for label in ('profit','cash'))
    publish('reasons',reasons)
    pairs=[]
    for label in ('profit','cash'):
        # 同证券同日成对才进入两列排名；每个并列值取平均名次。
        rs=[f'(rank() OVER(PARTITION BY trade_date ORDER BY {k})+'
            f'(count(*) OVER(PARTITION BY trade_date,{k})-1)/2.0) AS {k}_rank' for k in ('x','y')]
        pairs.append(f"""SELECT trade_date,'{label}' AS factor,count(*) AS pairs,
            count_if(abs(x-y)<=1e-12) AS equal_values,avg(abs(x-y)) AS mean_abs_difference,
            CASE WHEN count(*)>=3 AND stddev_pop(x_rank)>0 AND stddev_pop(y_rank)>0
            THEN corr(x_rank,y_rank) END AS paired_rank_correlation FROM
            (SELECT *,{','.join(rs)} FROM (SELECT trade_date,supplier_{label} AS x,strict_{label} AS y
            FROM panel WHERE supplier_{label} IS NOT NULL AND strict_{label} IS NOT NULL)) GROUP BY trade_date""")
    publish('strict_pairs',' UNION ALL '.join(pairs))
    return outputs


def build_panel(settings, core_path, frame, release, spec):
    reader=FrozenReader(settings)
    core=read(core_path)
    scope=HistoricalScope(settings)
    strict,strict_file=read_mart(settings,reader.file(release['mart']))
    plan_path=PROJECT_ROOT/spec['model_baseline']
    study=read(plan_path)
    if strict['inputs']!=scope.inputs or study['inputs']['acceptance']!=scope.inputs['acceptance']:
        raise ValueError('财务和实验分母来源不符')
    deps=dict(core=file_reference(settings,core_path),scope=scope.inputs['acceptance'],strict_mart=release['mart'],
              stage_plan=sha256(plan_path),implementation=sha256(__file__))
    root=settings.mart/'financial_exploratory_v1'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            manifest=read(dest)
            for ref in [*manifest['months'].values(),*manifest['outputs'].values()]:
                reader.file(ref)
            return dest
        run=root/('run-'+uuid.uuid4().hex)
        run.mkdir()
        months={}
        with duckdb.connect(config={'threads':2,'memory_limit':'3GB'}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.read_parquet(str(reader.file(frame['outputs']['issuer_metadata']))).create_view('meta')
            con.read_parquet(str(strict_file)).create_view('strict')
            con.execute('''CREATE TEMP TABLE events AS SELECT *, (day+?::INT)::TIMESTAMP AT TIME ZONE 'Asia/Shanghai' AS normal_at,
                (day+?::INT)::TIMESTAMP AT TIME ZONE 'Asia/Shanghai' AS delayed_at FROM read_parquet(?)''',
                [spec['time']['baseline_calendar_days'],spec['time']['sensitivity_calendar_days'],str(reader.file(core['outputs']['factor_events']))])
            if con.execute('SELECT count(*)<>count(distinct (security_id,day)) FROM events').fetchall()[0][0]:
                raise ValueError('财务状态同日键不唯一')
            for month,path in sorted(scope.months.items()):
                con.read_parquet(str(path)).create_view('anchor',replace=True)
                dest_month=run/(month+'.parquet')
                save(con,panel_sql(study['dates'],MAX_REPORT_AGE),dest_month)
                con.fetchall()
                con.read_parquet(str(dest_month)).create_view('written',replace=True)
                # 双向核对键集合，重复、误删和替换分别都能检测。
                mismatch=con.execute('''SELECT (SELECT count(*) FROM anchor)<>(SELECT count(*) FROM written)
                    OR (SELECT count(*)<>count(distinct (security_id,trade_date)) FROM written)
                    OR EXISTS(SELECT security_id,trade_date FROM anchor EXCEPT SELECT security_id,trade_date FROM written)
                    OR EXISTS(SELECT 1 FROM written WHERE event_day>=feature_available_at::DATE OR
                             delayed_event_day+?::INT>feature_available_at::DATE OR strict_usable_from>feature_available_at)''',
                    [spec['time']['sensitivity_calendar_days']]).fetchall()[0][0]
                if mismatch:
                    raise ValueError('分母、身份或可用日期对账失败 '+month)
                for label in ('profit','cash'):
                    different=con.execute(f"""SELECT count(*) FROM written WHERE tiered_{label}_tier='filing_verified'
                        AND (report_period IS DISTINCT FROM strict_report_period OR strict_{label} IS NULL
                             OR abs(tiered_{label}-strict_{label})>1e-12)""").fetchall()[0][0]
                    if different:
                        raise ValueError('公告等级未能与冻结严格版逐键对账 '+month+' '+label)
                months[month]=dest_month
            products=grouped(con,run,list(months.values()))
        reader.confirm_unchanged()
        scope.reader.confirm_unchanged()
        json_new(dest,dict(kind='financial_exploratory_mart_v1',dependencies=deps,
            months={m:file_reference(settings,p) for m,p in months.items()},
            outputs={k:file_reference(settings,p) for k,p in products.items()},research_ready=False,
            time=spec['time'],factor_ids=dict(profit=PAIR[0],cash=PAIR[1]),prospective_records=0,
            lineage='(security_id,event_day) in factor_events; tier:period/field/day in field_events; strict trace via pinned v3',
            supplier_time='supplier_date_assumed_next_midnight',strict_time='verified_official_disclosure_next_midnight'))
    return dest
