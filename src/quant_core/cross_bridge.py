"""有界后复权重叠核验：沿用所属月份的持久预算、Raw与网络保护。"""
from contextlib import ExitStack

import pandas as pd

from .bulk_capacity_runner import CapacitySession,StopCapacity
from .bulk_month import month_settings,fingerprint
from .bulk_month_runner import month_lock
from .bulk_quality import validate_response
from .bulk_tasks import TaskStore,task_spec,PILOT_SYMBOLS
from .cross_adjustment import compare_adjusted_bridge
from .interface_probe import PandaDataProbeProvider
from .lake import Lake,request_key
from .market_cache import calendar_days
from .market_month import read_json_reference,immutable_report,file_reference
from .provider import ProviderError


def bridge_inputs(settings,plan):
    from .cross_storage import read_core_reference
    frames=[];universes=[];states=[];facts=[]
    for ref in plan['source_versions']:
        tables,quality=read_core_reference(settings,ref)
        frames.append(tables['adjusted_close']);universes.append(tables['universe']);states.append(tables['status_daily'])
        facts.extend({'kind':'delisted','stock_code':r['stock_code'],'date':r['known_delisting_date']}
                     for r in quality.get('known_later_delisted_coverage',[]))
    def selected(parts):
        value=pd.concat(parts,ignore_index=True)
        return value.loc[value.stock_code.isin(plan['symbols'])&value.trade_date.between(pd.Timestamp(plan['start']),pd.Timestamp(plan['end']))].copy()
    return selected(frames),selected(universes),selected(states),facts


def make_bridge_plan(settings,parent,references,calendar_reference,*,start,end,target_period):
    from .cross_storage import read_core_reference
    if len(references)!=2 or len({r['period'] for r in references})!=2:raise ValueError('重叠核验需要两个明确月版本')
    periods=sorted(r['period'] for r in references)
    if pd.Period(periods[0],freq='M')+1!=pd.Period(periods[1],freq='M'):raise ValueError('重叠月份不相邻')
    if parent['period'] not in periods or target_period not in periods:raise ValueError('预算或研究月不在重叠范围')
    days=calendar_days(settings,calendar_reference,target_period)
    window=days[(days>=pd.Timestamp(start))&(days<=pd.Timestamp(end))]
    if len(window)<21 or pd.Timestamp(start).strftime('%Y-%m')!=periods[0] or pd.Timestamp(end).strftime('%Y-%m')!=periods[1]:
        raise ValueError('核验窗口不足或超出两个指定月份')
    target=next(r for r in references if r['period']==target_period)
    tables,_=read_core_reference(settings,target)
    codes=sorted(set(tables['universe'].stock_code))
    batch=min(500,20_000//len(window))
    if batch<100:raise ValueError('桥接窗口超出已验证证券日包络')
    flagged=set(tables['status_daily'].loc[lambda f:f.is_st.eq(True)|f.is_suspended.eq(True),'stock_code'])
    partial=set(tables['universe'].groupby('stock_code').size().loc[lambda f:f.lt(tables['universe'].trade_date.nunique())].index)
    identity=set(tables['universe'].loc[lambda f:f.identity_warning,'stock_code'])
    anchors=list(dict.fromkeys([c for c in PILOT_SYMBOLS if c in codes]+sorted(identity|partial)+sorted(flagged)))[:100]
    anchors+=sorted(set(codes)-set(anchors),key=fingerprint)[:100-len(anchors)]
    remaining=sorted(set(codes)-set(anchors))
    groups=[anchors]+[remaining[i:i+batch] for i in range(0,len(remaining),batch)]
    plan={'kind':'adjusted_overlap_bridge_v1','campaign':parent['campaign'],'period':parent['period'],'budget':parent['budget'],
        'parent_price_plan_hash':parent['fingerprint'],'source_versions':references,'calendar_reference':calendar_reference,
        'target_period':target_period,'start':start,'end':end,'symbols':codes,'market_sessions':len(window),'maximum_batch':batch}
    context={'bridge_identity':fingerprint(plan)}
    plan['tasks']=[task_spec('get_stock_daily_post',{'symbol':g,'start_date':start,'end_date':end,
        'fields':['symbol','date','close'],'indicator':'','st':True},expected_context=context,
        revision='independent-cross-month-overlap-v1') for g in groups]
    plan['fingerprint']=fingerprint(plan)
    return plan


class BridgeProvider(PandaDataProbeProvider):
    def __init__(self,settings,plan,*,allow_http,remaining):
        super().__init__(settings,allow_http=allow_http)
        self._approved={request_key(t['method'],t['params']) for t in plan['tasks']}
        self.max_calls=min(64,max(1,remaining));self.timeout=45;self.campaign=plan['campaign']

    def __enter__(self):
        super().__enter__();self.meta['scope']=self.campaign+':independent-adjustment-bridge';return self


class BridgeSession(CapacitySession):
    def __init__(self,settings,parent,plan,*,authorize_new_requests=False,**kwargs):
        kwargs.setdefault('max_new_calls',0);kwargs['run_call_ceiling']=64
        super().__init__(settings,None,plan,**kwargs)
        if self.max_new_calls and not authorize_new_requests:raise ValueError('桥接真实请求需要显式授权')
        if fingerprint({k:v for k,v in plan.items() if k!='fingerprint'})!=plan['fingerprint']:raise ValueError('桥接计划指纹不符')
        if (parent['fingerprint']!=plan['parent_price_plan_hash'] or parent['campaign']!=plan['campaign'] or parent['budget']!=plan['budget']):
            raise ValueError('桥接预算必须沿用绑定月份的冻结计划')
        rebuilt=make_bridge_plan(settings,parent,plan['source_versions'],plan['calendar_reference'],
            start=plan['start'],end=plan['end'],target_period=plan['target_period'])
        if rebuilt!=plan:raise ValueError('桥接任务、批次或范围不符合所选Core与容量包络')
        self.parent=parent;self.campaign=plan['campaign'];self.budget=plan['budget']
        self.prices,self.pool,_,self.lifecycle_facts=bridge_inputs(settings,plan)
        self.days=calendar_days(settings,plan['calendar_reference'],plan['target_period'])

    def _make_provider(self):
        return self.provider_factory() if self.provider_factory else BridgeProvider(self.settings,self.plan,
            allow_http=self.allow_http,remaining=self.budget-self.store.used())

    def _raw_metadata(self,identifier,metrics):
        return {'bulk_task_id':identifier,'month_campaign':self.campaign,'bridge_plan_hash':self.plan['fingerprint'],
            'parent_month_plan_hash':self.parent['fingerprint'],'network_metrics':metrics}

    def _quality(self,task,frame):
        codes=task['params']['symbol'];part=self.pool.loc[self.pool.stock_code.isin(codes)]
        keys=[[r.stock_code,r.trade_date.strftime('%Y%m%d')] for r in part.itertuples()]
        quality=validate_response(task['method'],task['params'],{'keys':keys},frame)
        if not quality['pass']:return quality
        actual=pd.MultiIndex.from_arrays([frame.symbol,pd.to_datetime(frame.date.astype(str),format='mixed')])
        expected=pd.MultiIndex.from_frame(part[['stock_code','trade_date']])
        outside=~actual.isin(expected);retired=pd.Series(False,index=frame.index)
        for fact in self.lifecycle_facts:
            retired|=frame.symbol.eq(fact['stock_code'])&pd.to_datetime(frame.date.astype(str),format='mixed').ge(fact['date'])
        quarantine=outside&retired.to_numpy()
        if quarantine.any():
            quality['official_post_delisting_keys_quarantined']=[list(map(str,k)) for k in actual[quarantine]]
        comparison=compare_adjusted_bridge(self.prices.loc[self.prices.stock_code.isin(codes)],frame.loc[~quarantine],self.days)
        quality['bridge']=comparison
        quality['pass']=comparison['pass']
        if not quality['pass']:quality['findings'].append({'check':'independent_adjusted_bridge','count':1,'severity':'ERROR'})
        return quality

    def run(self):
        with month_lock(self.settings,self.parent),Lake(month_settings(self.settings,self.parent)) as lake,ExitStack() as stack:
            self.lake,self.stack=lake,stack
            self.store=TaskStore(lake,self.campaign,self.budget);self.store.register(self.plan['tasks']);self.store.recover()
            self.started=self.store.used();stopped=None
            try:
                for task in self.plan['tasks']:
                    _,passed=self._one(task['task_id'])
                    if not passed:raise StopCapacity('independent_adjusted_bridge_failed')
            except (StopCapacity,ProviderError) as exc:
                stopped=exc.category if isinstance(exc,ProviderError) else str(exc)
            tasks=[self._task(t['task_id']) for t in self.plan['tasks']]
            passed=all(t['status']=='COMPLETED' and t['quality'] and t['quality']['pass'] for t in tasks)
            report={'kind':'adjusted_overlap_result_v1','plan':self.plan,'pass':passed,'status':'PASS' if passed else 'BLOCKED',
                'used_business_calls':self.store.used(),'new_business_calls':self.store.used()-self.started,
                'stopped_reason':stopped,'tasks':tasks,'research_ready':False}
        path=immutable_report(self.settings,'adjusted_overlap_result',report)
        return report|{'report_reference':file_reference(self.settings,path)}


def require_bridge(settings,report):
    """发布前重读哈希锁定证据，并核对每个目标代码和明确的三个Core版本。"""
    refs=report['source_versions']
    if len(refs)<2:return
    if not report.get('adjustment_bridge_reference'):raise ValueError('跨月Mart必须具有独立后复权重叠核验证据')
    bundle=read_json_reference(settings,report['adjustment_bridge_reference'])
    if bundle.get('kind')!='adjusted_bridge_bundle_v1' or bundle.get('source_versions')!=refs:raise ValueError('跨月桥接来源不符')
    target=report['target_period'];wanted=set(report.get('bridge_target_symbols',[]))
    if not wanted:raise ValueError('跨月核验缺目标证券范围')
    periods=sorted(r['period'] for r in refs)
    if any(pd.Period(a,freq='M')+1!=pd.Period(b,freq='M') for a,b in zip(periods,periods[1:])):
        raise ValueError('跨月输入不连续，不能跳过中间版本核验')
    required=set(zip(periods,periods[1:]))
    found=set()
    for reference in bundle['results']:
        evidence=read_json_reference(settings,reference);plan=evidence['plan']
        pair=tuple(sorted(r['period'] for r in plan['source_versions']))
        union=plan.get('kind')=='adjusted_union_bridge_v2'
        scope=set(plan['symbols'])
        if (pair in found or pair not in required or any(r not in refs for r in plan['source_versions']) or
            evidence.get('pass') is not True or evidence.get('status')!='PASS'):
            raise ValueError('跨月桥接未通过或范围不足')
        if union:
            # 外侧月份本来可能没有研究月IPO；只认这两个明确Core各自的完整并集。
            from .cross_storage import read_core_reference
            expected_scope=set().union(*(set(read_core_reference(settings,r)[0]['universe'].stock_code)
                                         for r in plan['source_versions']))
        else:expected_scope=wanted
        if scope!=expected_scope:
            raise ValueError('跨月桥接未通过或范围不足')
        if union:
            from .market_cache import combined_calendar
            calendar=combined_calendar(settings,plan['calendar_references'],list(pair))
        else:calendar=calendar_days(settings,plan['calendar_reference'],target)
        if report.get('market_calendar'):
            actual=pd.DatetimeIndex(pd.to_datetime(report['market_calendar']))
            left,right=pd.Timestamp(plan['start']),pd.Timestamp(plan['end'])
            if list(actual[(actual>=left)&(actual<=right)])!=list(calendar[(calendar>=left)&(calendar<=right)]):
                raise ValueError('跨月窗口交易日历不一致')
            calendar=actual
        elif fingerprint(calendar.strftime('%Y%m%d').tolist())!=report.get('calendar_version'):
            raise ValueError('跨月桥接与Mart交易日历版本不符')
        from .cross_month import window_plan
        windows=window_plan(calendar,target)
        first=max(windows['required_first_trade_day'],pd.Period(pair[0],freq='M').start_time.strftime('%Y%m%d'))
        last=min(windows['required_last_trade_day'],pd.Period(pair[1],freq='M').end_time.strftime('%Y%m%d'))
        if plan['start']>first or plan['end']<last:raise ValueError('跨月独立核验没有覆盖完整研究窗口')
        if union:
            comparison=evidence.get('aggregate_comparison') or {}
            if comparison.get('pass') is not True or comparison.get('stock_count')!=len(scope):raise ValueError('并集整体价格/收益验证未通过')
            found.add(pair)
            continue
        covered=set()
        for task in evidence['tasks']:
            quality=task.get('quality') or {}
            if task['status']!='COMPLETED' or quality.get('pass') is not True or not quality.get('bridge',{}).get('pass'):
                raise ValueError('跨月任务未通过')
            codes=set(task['params']['symbol'])
            if covered&codes:raise ValueError('跨月核验证券重复')
            covered|=codes
        if covered!=wanted:raise ValueError('跨月任务覆盖不足')
        found.add(pair)
    if found!=required:raise ValueError('缺少跨月独立核验')
