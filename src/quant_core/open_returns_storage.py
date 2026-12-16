"""明确字段Core版本＋既有动量版本→独立多周期Mart；无网络调用。"""
from pathlib import Path, PureWindowsPath

import duckdb
import pandas as pd

from .config import within_root
from .infra.hashing import fingerprint
from .cross_storage import query_cross_month
from .market_cache import calendar_days
from .infra.artifacts import read_json_reference, immutable_report, file_reference
from .market_period import month_bounds
from .open_returns import POLICY,IDENTITY_POLICY,FEATURES,build_open_labels,checked_horizons,window_requirements
from .return_identity import load_identity_evidence
from .post_open_core import read_open_core,read_open_bridge
from .research_storage import write_monthly_snapshot,attach_monthly_views,_digest


def build_open_mart(settings,*,core_references,feature_selection,calendar,bridge_references=(),horizons=(5,10,20),default_horizon=20,
                    identity_resolution_references=None):
    feature_quality=read_json_reference(settings,feature_selection['quality']);core_cache={}
    inherited=(feature_quality.get('return_identity_evidence') or {}).get('references',())
    identity=load_identity_evidence(settings,inherited if identity_resolution_references is None else identity_resolution_references)
    if feature_quality.get('return_identity_evidence')!=identity:raise ValueError('动量和标签的已验证身份来源不同')
    period=feature_quality['target_period'];periods=[];base_refs=[];groups={n:[] for n in ('universe','status_daily','post_open')};retired={}
    for ref in core_references:
        selected=read_json_reference(settings,ref);tables,open_quality,quality=read_open_core(settings,ref)
        core_cache[fingerprint(ref)]=(tables,open_quality,quality)
        periods.append(selected['period']);base_refs.append(selected['base_core'])
        for name in groups:groups[name].append(tables[name])
        retired.update({r['stock_code']:r['known_delisting_date'] for r in quality.get('known_later_delisted_coverage',[])})
    if periods!=sorted(set(periods)) or feature_quality['source_versions']!=base_refs:
        raise ValueError('动量与开盘标签必须选择相同且唯一的基础Core版本')
    if feature_quality['calendar_version']!=fingerprint(pd.DatetimeIndex(calendar).strftime('%Y%m%d').tolist()):
        raise ValueError('动量与标签的市场日历版本不同')
    base=query_cross_month(settings,period,'SELECT * FROM cross_mart.dataset',publication_id=feature_selection['publication_id'])
    # 发布ID必须与输入的quality/manifest哈希对应，不能将另一个特征版本冒充该版本。
    catalog=within_root(settings.warehouse,feature_selection['catalog'])
    with duckdb.connect(str(catalog),read_only=True) as con:
        row=con.execute('SELECT manifest_path,manifest_sha256,quality_path,quality_sha256 FROM mart_publications WHERE publication_id=?',[feature_selection['publication_id']]).fetchone()
    def matched(reference, recorded_path, digest):
        return PureWindowsPath(recorded_path).as_posix()==PureWindowsPath(reference['path']).as_posix() and digest==reference['sha256']
    if not row or not matched(feature_selection['manifest'],row[0],row[1]) or not matched(feature_selection['quality'],row[2],row[3]):
        raise ValueError('特征发布ID和所选证据不符')
    coverage=[]
    for ref in bridge_references:
        report=read_open_bridge(settings,ref,calendar,core_cache=core_cache)
        expected=[core_references[periods.index(p)] for p in report['periods']]
        if report['core_references']!=expected:raise ValueError('开盘桥接绑定其他Core版本')
        coverage.append({'periods':report['periods'],'symbols':report['symbols']})
    sources=[{'period':p,'selection':r} for p,r in zip(periods,core_references)]
    frame,report=build_open_labels(base,{n:pd.concat(parts,ignore_index=True) for n,parts in groups.items()},calendar,
        target_period=period,source_versions=sources,bridge_coverage=coverage,horizons=horizons,default_horizon=default_horizon,
        delisted=retired,identity_evidence=identity)
    frame['feature_version_id']=feature_selection['manifest']['sha256']
    report.update(feature_selection=feature_selection,feature_columns=list(FEATURES),bridge_references=list(bridge_references),
        frame_fingerprint=_digest(frame),features_unchanged=True)
    return frame,report


def publish_open_mart(settings,frame,report):
    if (report.get('policy_version') not in (POLICY,IDENTITY_POLICY) or not report.get('structural_pass') or report.get('research_ready') is not False or
        report.get('features_unchanged') is not True or _digest(frame)!=report.get('frame_fingerprint')):
        raise ValueError('开盘收益Mart质量、来源或内容不符')
    if len(frame)!=report['rows'] or frame.duplicated(['stock_code','trade_date']).any() or frame.research_ready.ne(False).any():raise ValueError('Mart候选分母或标记不符')
    if report['policy_version']==IDENTITY_POLICY and (not report.get('return_identity_evidence') or
            'security_id' not in frame or frame.duplicated(['security_id','trade_date']).any()):
        raise ValueError('稳定身份标签证据或唯一性不符')
    root=within_root(settings.mart,'candidate/open_returns_'+report['target_period'].replace('-',''))
    quality=file_reference(settings,immutable_report(settings,'open_returns_quality',report))
    snapshot=write_monthly_snapshot(settings,{'dataset':frame},report['source_versions']+[quality],root=root,
                                    allowed_tables=('dataset',),policy_version=report['policy_version'],lock_timeout=180)
    selection={'kind':report['policy_version'],'root':root.relative_to(settings.warehouse).as_posix(),'manifest':file_reference(settings,Path(snapshot['manifest'])),
        'quality':quality,'research_ready':False}
    return file_reference(settings,immutable_report(settings,'open_returns_selection',selection))


def query_open_mart(settings,reference,sql):
    selected=read_json_reference(settings,reference)
    if selected.get('kind') not in (POLICY,IDENTITY_POLICY) or selected.get('research_ready') is not False:raise ValueError('开盘Mart选择不符')
    quality=read_json_reference(settings,selected['quality']);read_json_reference(settings,selected['manifest'])
    if quality.get('structural_pass') is not True or quality.get('research_ready') is not False:raise ValueError('开盘Mart质量不符')
    statements=duckdb.extract_statements(sql)
    if len(statements)!=1 or statements[0].type!=duckdb.StatementType.SELECT:raise ValueError('只接受单条SELECT')
    root=within_root(settings.warehouse,selected['root'])
    if not root.is_relative_to(settings.mart/'candidate'):raise ValueError('开盘Mart目录越界')
    with duckdb.connect() as con:
        attach_monthly_views(con,root,within_root(settings.warehouse,selected['manifest']['path']),table_names=('dataset',),schema='open_mart')
        return con.execute(sql).fetchdf()


def history_companion_plan(settings,history,*,current_selections,calendars,horizons=(5,10,20),open_core_references=()):
    """不改冻结70/209和预算；新字段与动态研究依赖另存不可变附表。"""
    from .history_plan import validate_history_plan
    from .bulk_tasks import monthly_quote_tasks
    from .bulk_capacity import load_batch_policy
    from .cross_storage import read_core_reference
    validate_history_plan(settings,history);horizons=checked_horizons(horizons)
    loaded={y:calendar_days(settings,r,y+'-01') for y,r in calendars.items()};policy=load_batch_policy(settings)
    open_versions={}
    for reference in open_core_references:
        period=read_json_reference(settings,reference)['period']
        if period in open_versions:raise ValueError('补字段计划同月只能选择一个增量版本')
        open_versions[period]=reference
    months=[]
    for task in history['tasks']:
        if task['kind']!='month':continue
        period=task['period'];year=period[:4];windows=None
        if year in loaded:
            years={year};value=int(year)
            for step in (-1,1):
                current=value+step
                while str(current) in loaded:years.add(str(current));current+=step
            days=pd.DatetimeIndex(sorted({d for y in years for d in loaded[y]}))
            windows=window_requirements(days,period,horizons=horizons)
        body=[];missing=None;backfillable=None;identity_blocked=None;base=current_selections.get(period)
        if base:
            if base['core_reference']['period']!=period:raise ValueError('当前Core选择与月份不符')
            tables,_=read_core_reference(settings,base['core_reference']);pool=tables['universe']
            identity_blocked=int(pool.identity_warning.sum())
            if period in open_versions:
                if read_json_reference(settings,open_versions[period])['base_core']!=base['core_reference']:
                    raise ValueError('字段增量属于其他基础Core版本，不能抵扣修订后的缺口')
                data,_,_=read_open_core(settings,open_versions[period]);missing_pool=data['post_open'].loc[~data['post_open'].open_post_verified, ['stock_code','trade_date']]
                missing=len(missing_pool)
                # 旧身份隔离行不通过补价格解决，也不擅自删除原池。
                missing_pool=missing_pool.merge(pool[['stock_code','trade_date','identity_warning']],on=['stock_code','trade_date']).loc[lambda f:~f.identity_warning]
            else:
                missing=len(pool);missing_pool=pool.loc[~pool.identity_warning,['stock_code','trade_date']]
            backfillable=len(missing_pool)
            if backfillable:
                codes=set(missing_pool.stock_code);part=pool.loc[pool.stock_code.isin(codes)&~pool.identity_warning]
                start,end=month_bounds(period)
                body=monthly_quote_tasks(part,sorted(set(pool.trade_date)),batch_size=policy.maximum_size,start=start,end=end,
                    method='get_stock_daily_post',batch_policy=policy,expected_context={'base_core':base['core_reference'],'field_extension':'open_and_close'},post_open=True)
        months.append({'period':period,'base_core_reused':base['core_reference'] if base else None,
            'open_core':open_versions.get(period),'missing_verified_open_keys':missing,'backfill_body_tasks':body,
            'backfillable_missing_open_keys':backfillable,'identity_blocked_keys':identity_blocked,
            'backfill_body_calls':len(body) if base else None,'future_month_post_fields':['symbol','date','open','close'],
            'research_window':windows,'calendar_prerequisite':year if windows is None else None,
            'maximum_exit_offset':max(horizons)+1,'execution_authorized':False})
    return {'kind':'post_open_history_companion_v1','parent_history_fingerprint':history['fingerprint'],
        'history_id':history['history_id'],'global_budget':history['global_budget'],'month_budget':history['month_budget'],
        'frozen_task_count':len(history['tasks']),'horizons':list(horizons),'months':months,
        'budget_rule':'same existing global/month ledgers; no new scope or budget reset',
        'legacy_Mart_tasks':'unchanged V1; new open-label dependency graph is this companion, not an in-place target replacement',
        'research_ready':False,'execution_authorized':False}
