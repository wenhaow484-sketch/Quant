"""按月构建轻量增量特征；同依赖直接复用，不复制行情、旧Mart或标签。"""
import json
from pathlib import Path
import time

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .experiment_plan import BASE_FEATURES, EXTRA_FEATURES, FEATURE_DEFINITIONS, FEATURE_VERSION
from .experiment_inputs import json_values
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .price_volume_features import feature_context, prepare_factor_table


def verify_identity_bindings(bundle, references):
    """验明旧身份结论及当时的证据原件，不重跑50个月的全池身份修复。"""
    verified = getattr(bundle, '_feature_identity_verified', set())
    for ref in references:
        if ref['sha256'] in verified:
            continue
        value = bundle.reader.json(ref)
        if not value.get('security_id') or not value.get('price_probes') or not value.get('official_evidence'):
            raise ValueError('冻结身份映射缺少已验收的价态/官方来源')
        bundle.reader.file(value['original_price_plan'])
        official = bundle.reader.json(value['official_evidence'])
        def documents(node):
            if isinstance(node, dict):
                if 'path' in node and 'sha256' in node:
                    bundle.reader.file(node)
                for item in node.values(): documents(item)
            elif isinstance(node, list):
                for item in node: documents(item)
        documents(official)
        for probe in value['price_probes']:
            raw = probe['record']
            meta = bundle.reader.json(dict(path=raw['manifest_path'],sha256=raw['manifest_sha256']))
            bundle.reader.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256']))
        verified.add(ref['sha256'])
    bundle._feature_identity_verified = verified


def feature_root(bundle):
    return bundle.settings.mart/'features'/FEATURE_VERSION


def feature_inputs(bundle, period):
    context = feature_context(bundle.calendar, period, bundle.periods)
    sources = {k:[] for k in ('mart','daily_prices','adjusted_close','status_daily')}
    refs = []
    evidence = {}
    for p in context['periods']:
        month, path = bundle.month(p)
        sources['mart'].append(str(path))
        refs.extend([bundle.month_refs[p], month['partition']])
        for ref in month.get('identity_evidence', []):
            evidence[ref['sha256']] = ref
        base = bundle.history['monthly'][p]['base_core']
        quality = bundle.reader.json(base['quality'])
        if quality.get('structural_pass') is not True or quality.get('execution_complete') is not True:
            raise ValueError('因子Core未通过所需原质量门')
        refs.extend([base['quality'], base['manifest']])
        for table in ('daily_prices','adjusted_close','status_daily'):
            path = bundle.reader.partition(base, table)
            sources[table].append(str(path))
            refs.append({k:bundle.reader.inputs[path][k] for k in ('path','sha256')})
    verify_identity_bindings(bundle, evidence.values())
    refs.extend(evidence.values())
    for left, right in zip(context['periods'], context['periods'][1:]):
        boundary = bundle.history['completed_open_close_boundaries'][left+':'+right]
        for ref in boundary['open_evidence']:
            report = bundle.reader.json(ref)
            if (report.get('pass') is not True or report['periods'] != [left,right]
                    or report['core_references'] != [bundle.history['monthly'][p]['open_selection'] for p in (left,right)]
                    or report['maximum_price_differences'] != {'open_post':0.,'close_post':0.}):
                raise ValueError('特征跨月复权证据与冻结Core不符')
            refs.append(ref)
    descriptor = dict(feature_version=FEATURE_VERSION, definitions=FEATURE_DEFINITIONS, period=period,
        sources=sorted({r['path']:r for r in refs}.values(), key=lambda r:r['path']),
        calendar_sha256=bundle.snapshot['calendar_sha256'],
        first_day=str(context['first_day'].date()), last_day=str(context['last_day'].date()),
        missing_periods=context['missing_periods'], missing_calendar_prefix=context['missing_calendar_prefix'],
        calculation_sha256=sha256(Path(__file__).with_name('price_volume_features.py')))
    return context, sources, descriptor


def feature_partition(bundle, period, *, build=False, progress=lambda _:None):
    context, sources, descriptor = feature_inputs(bundle, period)
    digest = fingerprint(descriptor)
    root = feature_root(bundle)/digest
    manifest = root/(period+'.json')
    if manifest.exists():
        ref = file_reference(bundle.settings, manifest)
        report = bundle.reader.json(ref)
        if report.get('status') != 'complete' or report['dependencies'] != descriptor or report['research_ready'] is not False:
            raise ValueError('已有特征分区依赖或验收标记冲突')
        bundle.reader.file(report['partition'])
        progress(dict(feature_month=period,reused=True,rows=report['rows']))
        return ref, report
    if not build:
        raise ValueError(f'{period}缺少匹配且已验收的特征；先执行features')
    with duckdb.connect(config={'threads':2,'memory_limit':'768MB','temp_directory':''}) as con:
        prepare_factor_table(con, sources, bundle.calendar, start=context['first_day'], end=context['last_day'])
        frame = con.execute('''SELECT security_id,stock_code,trade_date,realized_vol_20,amount_ratio_5_20,
                realized_vol_20_status,amount_ratio_5_20_status
            FROM factors WHERE strftime(trade_date,'%Y-%m')=? ORDER BY stock_code,trade_date''',[period]).df()
        scanned = con.execute('SELECT count(*) FROM factor_inputs').fetchone()[0]
    if len(frame) != bundle.month(period)[0]['rows'] or frame.duplicated(['security_id','trade_date']).any():
        raise ValueError('特征分区未保留原Mart业务键')
    frame['feature_available_at'] = (frame.trade_date+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    root.mkdir(parents=True, exist_ok=True)
    path = root/(period+'.parquet')
    if path.exists():
        with duckdb.connect() as con:
            saved = con.execute('SELECT * FROM read_parquet(?)',[str(path)]).df()
        pd.testing.assert_frame_equal(saved,frame,check_dtype=False,check_exact=True)
    else:
        parquet_new(frame,path)
    report = dict(kind='price_volume_features_v1',status='complete',research_ready=False,
        dependencies=descriptor,rows=len(frame),input_rows=scanned,partition=file_reference(bundle.settings,path),
        business_key=['security_id','trade_date'],
        nonnull={k:int(frame[k].notna().sum()) for k in EXTRA_FEATURES},
        missing_reasons={k:frame[k+'_status'].value_counts().astype(int).to_dict() for k in EXTRA_FEATURES},
        available_at='T15:01 Asia/Shanghai assumed; historical arrival unverified')
    json_new(manifest,report)
    progress(dict(feature_month=period,reused=False,rows=len(frame),nonnull=report['nonnull']))
    return file_reference(bundle.settings,manifest), report


def training_feature_audit(bundle, parts):
    with duckdb.connect(config={'threads':2,'memory_limit':'768MB','temp_directory':''}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        # 对齐月分区后再连接，避免为较长初始训练范围建立全历史特征哈希表。
        # 投影、候选条件和成熟条件保持相同；不改变已验收特征分区。
        created = False
        for period, (_, part) in zip(bundle.selected_periods, parts):
            month = pd.Period(period, 'M')
            start = bundle.plan.boundaries[0].tz_localize(None)
            end = bundle.plan.boundaries[1].tz_localize(None)
            if month.end_time < start-pd.Timedelta(days=40) or month.start_time > end:
                continue
            con.execute('''CREATE OR REPLACE TEMP TABLE audit_month AS SELECT m.stock_code,m.security_id,m.trade_date,
            m.mom_5,m.mom_10,m.mom_20,f.realized_vol_20,f.amount_ratio_5_20,
            f.realized_vol_20_status,f.amount_ratio_5_20_status,
            m.label_open_post_valid_20 AND m.label_open_post_available_at_20<? AS supervised
            FROM read_parquet(?) m LEFT JOIN read_parquet(?) f USING(security_id,stock_code,trade_date)
            WHERE m.earliest_decision_at>=? AND m.earliest_decision_at<?
              AND m.trade_date BETWEEN ? AND ? AND m.entry_candidate AND m.features_valid
              AND m.feature_available_at<m.earliest_decision_at''',
            [bundle.plan.boundaries[1],str(bundle.month(period)[1]),str(bundle.reader.file(part['partition'])),bundle.plan.boundaries[0],bundle.plan.boundaries[1],
             pd.Timestamp(bundle.plan.dates['signal_start']),pd.Timestamp(bundle.plan.dates['signal_end'])])
            if con.execute('SELECT count(*)<>count(DISTINCT(security_id,trade_date)) FROM audit_month').fetchone()[0]:
                raise ValueError('训练因子诊断连接膨胀')
            if con.execute("SELECT count(*) FROM audit_month WHERE strftime(trade_date,'%Y-%m')<>?",[period]).fetchone()[0]:
                raise ValueError('训练审计分区包含其他月份，不能假定跨月键互斥')
            prefix = 'INSERT INTO train_features ' if created else 'CREATE TEMP TABLE train_features AS '
            con.execute(prefix+'SELECT * FROM audit_month')
            con.execute('DROP TABLE audit_month')
            created = True
        if not created:
            raise ValueError('初始训练审计没有匹配的月分区')
        summary, extremes = {}, []
        for name in EXTRA_FEATURES:
            row = con.execute(f'''SELECT count(*) candidates,count_if(supervised) supervised,count({name}) valid,
                count_if(NOT isfinite({name})) nonfinite,quantile_cont({name},[0,.01,.5,.99,1]) quantiles,
                count_if({'abs('+name+')>2' if name.startswith('amount') else name+'>2'}) diagnostic_extremes
                FROM train_features''').df().iloc[0].to_dict()
            row['reasons'] = dict(con.execute(f'SELECT {name}_status,count(*) FROM train_features GROUP BY 1').fetchall())
            summary[name] = row
            extremes.append(con.execute(f'''SELECT stock_code,security_id,trade_date,{name} AS value,'{name}' feature
                FROM train_features ORDER BY abs({name}) DESC NULLS LAST,stock_code,trade_date LIMIT 20''').df())
        columns = ','.join(f'corr({f},{m}) AS {f}_{m}' for f in EXTRA_FEATURES for m in BASE_FEATURES)
        correlations = con.execute(f'SELECT trade_date,{columns} FROM train_features GROUP BY trade_date ORDER BY trade_date').df()
    return summary,correlations,pd.concat(extremes,ignore_index=True)


def build_features(bundle, registration, *, only=None, progress=print, peak_memory=lambda:None):
    started = time.monotonic()
    requested = set(bundle.selected_periods if only is None else only)
    if not requested or not requested.issubset(bundle.selected_periods):
        raise ValueError('特征月份超出方案')
    parts = [feature_partition(bundle,p,build=True,progress=progress) for p in bundle.selected_periods if p in requested]
    if only is not None:
        bundle.check_protection()
        return dict(months=len(parts),partial=True)
    summary,correlations,extremes = training_feature_audit(bundle,parts)
    bundle.check_protection()
    from .experiment_inputs import plan_directory
    root = plan_directory(bundle.settings,bundle.plan)/'feature_audits'
    root.mkdir(parents=True,exist_ok=True)
    import tempfile
    directory=Path(tempfile.mkdtemp(prefix='audit-',dir=root))
    parquet_new(correlations,directory/'training_correlations.parquet')
    parquet_new(extremes,directory/'training_extremes.parquet')
    report=dict(kind='price_volume_training_feature_audit_v1',status='complete',research_ready=False,
        plan_hash=bundle.plan.plan_hash,registration=registration,features=[ref for ref,_ in parts],
        training=summary,correlations=correlations.drop(columns='trade_date').mean().to_dict(),
        outputs={p.name:file_reference(bundle.settings,p) for p in directory.glob('*.parquet')},
        protection=bundle.protection_record(),elapsed_seconds=time.monotonic()-started,
        peak_working_set_bytes=peak_memory(),input_rows=sum(r['input_rows'] for _,r in parts),
        feature_bytes=sum((bundle.settings.warehouse/r['partition']['path']).stat().st_size for _,r in parts))
    json_new(directory/'audit.json',json_values(report))
    return json_values(dict(audit=file_reference(bundle.settings,directory/'audit.json'),training=summary,correlations=report['correlations']))
