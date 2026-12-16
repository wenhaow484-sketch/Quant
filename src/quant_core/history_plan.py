"""轻量历史任务图：明确月份/版本、估算和依赖；生成计划不等于采集授权。"""
import math

import pandas as pd
import duckdb

from .infra.hashing import fingerprint
from .infra.artifacts import read_json_reference, immutable_report
from .market_cache import calendar_days
from .market_period import month_period
from .config import within_root
from .infra.hashing import sha256

POLICY='shsz-history-scheduler-v1'
PILOTS={
    'pilot_2021':{'months':['2021-01','2021-02'],'reason':'2020-12退市新规后；样本起点与2020前史缺口'},
    'pilot_2024':{'months':['2024-05','2024-06'],'reason':'2024-04规则修订后的ST/退市、IPO和停牌'},
    'pilot_cross_year_2026':{'months':['2025-12','2026-01'],'reason':'跨年自然日日历及2025代码变更生效后的身份'},
    'pilot_2026_rules':{'months':['2026-07','2026-08'],'reason':'2026-07交易规则修订生效期；近期数据边界'},
}


def validate_core_evidence(settings,ref):
    quality=read_json_reference(settings,ref['quality']);manifest=read_json_reference(settings,ref['manifest'])
    if (quality.get('structural_pass') is not True or quality.get('execution_complete') is not True or
        quality.get('research_ready') is not False or manifest.get('research_ready') is not False or
        quality['period']!=ref['period'] or quality.get('confirmed_pool_omitted_security_days')):
        raise ValueError('Core版本未通过候选门或存在确认遗漏')
    root=within_root(settings.warehouse,ref['root'])
    if not root.is_relative_to(settings.core):raise ValueError('Core种子根越界')
    if any(sha256(within_root(root,item['path']))!=item['sha256'] for item in manifest['files']):
        raise ValueError('已选Core文件变化，不能重复使用或自动切换其他版本')
    with duckdb.connect(str(within_root(settings.warehouse,ref['catalog'])),read_only=True) as con:
        saved=con.execute('SELECT manifest_path,manifest_sha256,quality_path,quality_sha256 FROM month_publications WHERE publication_id=?',[ref['publication_id']]).fetchone()
    if not saved or list(saved)!=[ref['manifest']['path'],ref['manifest']['sha256'],ref['quality']['path'],ref['quality']['sha256']]:
        raise ValueError('Core发布ID与明确清单不一致')
    return quality


def month_dependencies(period,calendar=None):
    if calendar is not None:
        from .cross_month import window_plan
        windows=window_plan(calendar,period);needed=set(windows['required_months']);value=pd.Period(period,freq='M')
        if windows['calendar_left_sessions_missing']:needed.update(str(value+i) for i in (-2,-1))
        if windows['calendar_right_sessions_missing']:needed.update(str(value+i) for i in (1,2))
        return sorted(needed)
    # 春节短月可能使20/21日跨过第二个月，未知日历不能硬编码只需相邻月。
    value=pd.Period(period,freq='M')
    return [str(value+i) for i in range(-2,3)]


def month_estimate(sessions=None,*,reused=False):
    if reused:return {'normal_calls_range':[0,0],'status':'EXPLICIT_CORE_REUSE','stocks':None}
    days=[sessions] if sessions is not None else list(range(14,24))
    counts=[math.ceil(d/3)+4+2*math.ceil(n/min(1000,20_000//d)) for d in days for n in (4000,6500)]
    return {'normal_calls_range':[min(counts),max(counts)],'status':'ASSUMPTION_UNTIL_POOL_DISCOVERED',
        'stocks_assumption_range':[4000,6500],'market_sessions':sessions,
        'sessions_assumption_range':None if sessions else [14,23],
        'basis':'T ceil(D/3), two market states, two price families, two independent checks; calendar/bridge/retries separate'}


def make_history_plan(settings,seeds,*,start='2021-01',end='2026-10',global_budget=7000,month_budget=100,version=1):
    start,end=month_period(start),month_period(end)
    if start>end or type(version) is not int or version<1:raise ValueError('非法历史范围/版本')
    if type(global_budget) is not int or global_budget<1 or type(month_budget) is not int or month_budget<1:
        raise ValueError('历史规划数值须为正整数；不作为运行调用上限')
    periods=[str(p) for p in pd.period_range(start,end,freq='M')]
    core_seeds=seeds.get('months',{});calendars=seeds.get('calendars',{})
    for period,seed in core_seeds.items():
        if period not in periods or seed['core_reference']['period']!=period:raise ValueError('种子Core超出范围')
        validate_core_evidence(settings,seed['core_reference'])
        if seed.get('price_plan'):read_json_reference(settings,seed['price_plan'])
    days={year:calendar_days(settings,ref,year+'-01') for year,ref in calendars.items()}
    tasks=[]
    for period in periods:
        cal=days.get(period[:4]);sessions=None if cal is None else int((cal.strftime('%Y-%m')==period).sum())
        dependencies=month_dependencies(period,cal)
        seed=core_seeds.get(period)
        tasks.append({'job_id':'month:'+period,'kind':'month','period':period,'dependencies':[],
            'campaign':(read_json_reference(settings,seed['price_plan'])['campaign'] if seed and seed.get('price_plan') else 'market_'+period.replace('-','')+'_v'+str(version)),
            'month_budget':month_budget,'reuse':seed,'calendar_dependency':period[:4],
            'stages':['annual_calendar','historical_T_union_S_true','market_ST_and_suspension','plain_prices','post_close','independent_checks','candidate_Core'],
            'estimate':month_estimate(sessions,reused=bool(seed))})
        tasks.append({'job_id':'mart:'+period,'kind':'mart','period':period,
            'dependencies':['month:'+p for p in dependencies if p in periods],
            'context_months':dependencies,'external_context_months':[p for p in dependencies if p not in periods],
            'reuse':seeds.get('marts',{}).get(period),'research_ready':False})
    for left,right in zip(periods,periods[1:]):
        tasks.append({'job_id':'bridge:'+left+':'+right,'kind':'bridge','period':right,'left':left,'right':right,
            'dependencies':['month:'+left,'month:'+right],'owner_month':right,
            'scope':'union_of_both_frozen_pools_full_adjacent_months',
            'estimate':{'normal_calls_range':[9,16],'basis':'assumed 4000-6500 union codes; <=20000 security-days/batch; explicit compatible evidence may reduce calls'}})
    for task in tasks:
        if task['kind']=='mart' and task['reuse']:
            quality=read_json_reference(settings,task['reuse']['quality'])
            if quality.get('research_ready') is not False:raise ValueError('Mart种子必须保持候选')
            task['dependencies']=['month:'+r['period'] for r in quality['source_versions']]
            task['context_months']=[r['period'] for r in quality['source_versions']]
    normal=[t['estimate']['normal_calls_range'] for t in tasks if t['kind']=='month']
    plan={'kind':POLICY,'history_id':'history_'+start.replace('-','')+'_'+end.replace('-','')+'_v'+str(version),
        'start':start,'end':end,'global_budget':global_budget,'month_budget':month_budget,'tasks':tasks,'seeds':seeds,
        'pilots':{name:value|{'jobs':['month:'+p for p in value['months'] if p in periods]+[
            'bridge:'+value['months'][0]+':'+value['months'][1]],'maximum_month_budget':2*month_budget,
            'execution_authorized':False} for name,value in PILOTS.items() if set(value['months']).issubset(periods)},
        'forecast':{'new_months':sum(t['kind']=='month' and not t['reuse'] for t in tasks),
            'normal_month_calls_range':[sum(v[i] for v in normal) for i in (0,1)],
            'bridge_calls_range':[9*(len(periods)-1),16*(len(periods)-1)],
            'annual_calendar_calls_upper':len({p[:4] for p in periods}-set(calendars)),
            'data_transfer_assumption_GB':[0.4,1.0],'disk_assumption_GB':[1.5,4.0],
            'serial_hours_assumption':[8,14],'basis':'prior May/July measurements projected; not frozen supplier limits or billing'},
        'execution_authorized':False,'research_ready':False}
    return plan|{'fingerprint':fingerprint(plan)}


def save_history_plan(settings,plan):
    return immutable_report(settings,'history_plan',plan)


def validate_history_plan(settings,plan):
    if plan.get('kind')!=POLICY or fingerprint({k:v for k,v in plan.items() if k!='fingerprint'})!=plan.get('fingerprint'):
        raise ValueError('历史计划指纹不符')
    if len({t['job_id'] for t in plan['tasks']})!=len(plan['tasks']):raise ValueError('历史任务重复')
    if make_history_plan(settings,plan['seeds'],start=plan['start'],end=plan['end'],global_budget=plan['global_budget'],
        month_budget=plan['month_budget'],version=int(plan['history_id'].rsplit('_v',1)[1]))!=plan:
        raise ValueError('任务范围或依赖不符合冻结历史计划')
