"""相邻月完整并集核验：复用已通过且版本相同的独立Raw，只补未覆盖业务键。"""
from contextlib import ExitStack
from dataclasses import replace

import duckdb
import pandas as pd

from .bulk_capacity_runner import CapacitySession,StopCapacity
from .infra.hashing import fingerprint
from .bulk_month import month_settings, read_reference
from .bulk_month_runner import month_lock
from .bulk_tasks import TaskStore,task_spec,POST_OPEN_FIELDS
from .bulk_quality import validate_response
from .cross_adjustment import compare_adjusted_bridge
from .cross_bridge import BridgeProvider,bridge_inputs
from .cross_storage import read_core_reference
from .lake import Lake
from .config import within_root
from .locking import exclusive_file_lock
from .market_cache import combined_calendar
from .infra.artifacts import read_json_reference, immutable_report, file_reference
from .market_period import month_bounds
from .provider import ProviderError


def expected_keys(pool):
    return set(zip(pool.stock_code,pool.trade_date.dt.strftime('%Y%m%d')))


def make_union_bridge(settings,parent,references,calendars,*,prior_results=(),post_open=False):
    if type(post_open) is not bool:raise ValueError('桥接开盘字段须为显式布尔')
    include_open=post_open or bool(parent.get('post_fields'))
    periods=sorted(r['period'] for r in references)
    if len(periods)!=2 or pd.Period(periods[0],freq='M')+1!=pd.Period(periods[1],freq='M'):
        raise ValueError('并集核验只接受两个相邻月')
    days=combined_calendar(settings,calendars,periods)
    start,end=month_bounds(periods[0])[0],month_bounds(periods[1])[1]
    universe=pd.concat([read_core_reference(settings,r)[0]['universe'] for r in references],ignore_index=True)
    keys=expected_keys(universe);covered=set();reuse=[];seen=set();open_cache={}
    for reference in prior_results:
        report=read_json_reference(settings,reference)
        if report.get('kind')=='shsz-post-open-bridge-v1':
            bases=[read_json_reference(settings,r)['base_core'] for r in report['core_references']]
            if bases!=references:continue
            from .post_open_core import read_open_bridge
            report=read_open_bridge(settings,reference,days,core_cache=open_cache)
            candidates=[report['probe_reference']]
        else:
            old=report['plan']
            if not report.get('pass') or old['source_versions']!=references:continue
            if old.get('kind')=='adjusted_union_bridge_v2':
                candidates=report.get('raw_references',[])
            else:
                candidates=[]
                with duckdb.connect(str(month_settings(settings,old).catalog),read_only=True) as con:
                    reader=Lake(settings)
                    for task in report['tasks']:
                        if task['status']!='COMPLETED' or not (task.get('quality') or {}).get('pass'):continue
                        record=reader._record(con.execute('SELECT * FROM raw_batches WHERE batch_id=?',[task['raw_batch_id']]).fetchone())
                        candidates.append({'record':record,'method':task['method'],'params':task['params']})
        for ref in candidates:
            if ref['record']['batch_id'] in seen:continue
            params=ref['params'];codes=set(params['symbol'])
            if include_open and 'open' not in (params.get('fields') or []):continue
            eligible={k for k in keys if k[0] in codes and params['start_date']<=k[1]<=params['end_date']}
            if not eligible-covered:continue
            reuse.append(ref|{'independent_quality_reference':reference});covered|=eligible;seen.add(ref['record']['batch_id'])
    missing=keys-covered;groups={};by_code={};covered_codes={s for s,d in covered}
    for code,date in missing:by_code.setdefault(code,[]).append(date)
    for code in sorted(set(universe.stock_code)):
        dates=tuple(sorted(by_code.get(code,[])))
        if not dates:continue
        # 新代码可合并成整窗请求；已部分验证的代码只请求缺失日期段。
        span=(start,end) if code not in covered_codes else (dates[0],dates[-1])
        groups.setdefault(span,[]).append(code)
    identity={'kind':'adjusted_union_bridge_v2','campaign':parent['campaign'],'period':parent['period'],'budget':parent['budget'],
        'parent_price_plan_hash':parent['fingerprint'],'source_versions':references,'calendar_references':calendars,
        'start':start,'end':end,'symbols':sorted(set(universe.stock_code)),'reuse':reuse,'expected_keys':len(keys),
        'independent_cached_keys':len(covered)}
    if include_open:identity['post_fields']=list(POST_OPEN_FIELDS)
    tasks=[]
    for (first,last),codes in sorted(groups.items()):
        sessions=int(((days>=pd.Timestamp(first))&(days<=pd.Timestamp(last))).sum())
        size=min(500,20_000//max(sessions,1));offset=0
        while offset<len(codes):
            count=min(100 if not tasks else size,len(codes)-offset);chosen=codes[offset:offset+count];offset+=count
            tasks.append(task_spec('get_stock_daily_post',{'symbol':chosen,'start_date':first,'end_date':last,
                'fields':identity.get('post_fields',['symbol','date','close']),'indicator':'','st':True},expected_context={'union_bridge':fingerprint(identity)},revision='independent-union-bridge-v2'))
    identity['tasks']=tasks
    return identity|{'fingerprint':fingerprint(identity)}


class UnionBridgeSession(CapacitySession):
    def __init__(self,settings,parent,plan,*,authorize_new_requests=True,**kwargs):
        kwargs.setdefault('max_new_calls',None)
        super().__init__(settings,None,plan,**kwargs)
        if (plan['parent_price_plan_hash']!=parent['fingerprint'] or plan['campaign']!=parent['campaign'] or
            fingerprint({k:v for k,v in plan.items() if k!='fingerprint'})!=plan['fingerprint']):raise ValueError('并集计划不符')
        self.parent=parent;self.campaign=parent['campaign'];self.budget=parent['budget']
        if ('post_fields' in plan and plan['post_fields']!=POST_OPEN_FIELDS) or (parent.get('post_fields') and plan.get('post_fields')!=parent['post_fields']):
            raise ValueError('桥接后复权字段未知或降级，不能修改旧价格计划')
        self.prices,self.pool,_,self.facts=bridge_inputs(settings,plan)
        self.days=combined_calendar(settings,plan['calendar_references'],[r['period'] for r in plan['source_versions']])
        periods=sorted(r['period'] for r in plan['source_versions'])
        if (len(periods)!=2 or pd.Period(periods[0],freq='M')+1!=pd.Period(periods[1],freq='M') or
            (plan['start'],plan['end'])!=(month_bounds(periods[0])[0],month_bounds(periods[1])[1]) or
            plan['budget']!=parent['budget'] or set(plan['symbols'])!=set(self.pool.stock_code)):
            raise ValueError('并集范围/预算不符')
        base={k:v for k,v in plan.items() if k not in ('tasks','fingerprint')}
        for task in plan['tasks']:
            p=task['params'];sessions=int(((self.days>=pd.Timestamp(p['start_date']))&(self.days<=pd.Timestamp(p['end_date']))).sum())
            if (task['method']!='get_stock_daily_post' or set(p)!={'symbol','start_date','end_date','fields','indicator','st'} or
                p['fields']!=plan.get('post_fields',parent.get('post_fields',['symbol','date','close'])) or p['indicator']!='' or p['st'] is not True or
                not 1<=len(p['symbol'])<=500 or len(p['symbol'])!=len(set(p['symbol'])) or
                not set(p['symbol']).issubset(set(plan['symbols'])) or
                not plan['start']<=p['start_date']<=p['end_date']<=plan['end'] or sessions*len(p['symbol'])>20_000 or
                task!=task_spec(task['method'],p,expected_context={'union_bridge':fingerprint(base)},revision='independent-union-bridge-v2')):
                raise ValueError('并集任务超出冻结范围/容量')

    def _make_provider(self):
        return self.provider_factory() if self.provider_factory else BridgeProvider(self.settings,self.plan,
            allow_http=self.allow_http)

    def _quality(self,task,frame):
        p=task['params'];part=self.pool.loc[self.pool.stock_code.isin(p['symbol'])&self.pool.trade_date.between(pd.Timestamp(p['start_date']),pd.Timestamp(p['end_date']))]
        quality=validate_response(task['method'],p,{'keys':sorted(expected_keys(part))},frame)
        if frame.duplicated(['symbol','date']).any():quality['pass']=False
        return quality

    def _raw_metadata(self,identifier,metrics):
        return {'bulk_task_id':identifier,'month_campaign':self.campaign,'bridge_plan_hash':self.plan['fingerprint'],'network_metrics':metrics}

    def run(self, *, independent_ledger=None):
        scoped = month_settings(self.settings,self.parent)
        lock = month_lock(self.settings,self.parent)
        if independent_ledger is not None:
            # Reusing an older month's Core must never rebind that month's collection
            # budget or mix new bridge tasks into its previously published job ledger.
            ledger = within_root(self.settings.state,independent_ledger)
            scoped = replace(self.settings,catalog=ledger)
            lock = exclusive_file_lock(ledger.with_suffix('.lock'))
        with lock,Lake(scoped) as lake,ExitStack() as stack:
            self.lake,self.stack=lake,stack;self.store=TaskStore(lake,self.campaign,self.budget)
            self.store.register(self.plan['tasks']);self.store.recover();self.started=self.store.used();stopped=None
            frames=[];references=[]
            for ref in self.plan['reuse']:
                frames.append(read_reference(self.settings,ref)[0]);references.append(ref)
            try:
                for task in self.plan['tasks']:
                    frame,passed=self._one(task['task_id'])
                    if not passed:raise StopCapacity('union_bridge_fragment_quality')
                    frames.append(frame);record=self._record_for(self._task(task['task_id']))
                    references.append({'record':record,'method':task['method'],'params':task['params']})
            except (StopCapacity,ProviderError) as exc:stopped=exc.category if isinstance(exc,ProviderError) else str(exc)
            comparison=None;quarantined=[]
            if stopped is None and frames:
                probe=pd.concat(frames,ignore_index=True);probe['date']=pd.to_datetime(probe.date.astype(str),format='mixed').dt.strftime('%Y%m%d')
                pairs=list(zip(probe.symbol,probe.date));keys=expected_keys(self.pool)
                retired={f['stock_code']:pd.Timestamp(f['date']).strftime('%Y%m%d') for f in self.facts}
                mask=[k not in keys and k[0] in retired and k[1]>=retired[k[0]] for k in pairs]
                quarantined=[list(k) for k,q in zip(pairs,mask) if q]
                probe=probe.loc[~pd.Series(mask).to_numpy()]
                from .identity_alias import quarantine_alias_prices
                normalized=probe.rename(columns={'symbol':'stock_code','date':'trade_date','close':'close_post'}).copy()
                normalized['trade_date']=pd.to_datetime(normalized.trade_date.astype(str),format='mixed')
                normalized,aliases=quarantine_alias_prices(self.settings,self.plan['source_versions'],self.prices,normalized,columns=['close_post'])
                probe=probe.loc[normalized.index]
                if probe.groupby(['symbol','date']).close.nunique(dropna=False).gt(1).any():stopped='independent_values_conflict'
                else:comparison=compare_adjusted_bridge(self.prices,probe.drop_duplicates(['symbol','date']),self.days)
            passed=bool(stopped is None and comparison and comparison['pass'])
            result={'kind':'adjusted_union_result_v2','plan':self.plan,'pass':passed,'status':'PASS' if passed else 'BLOCKED',
                'aggregate_comparison':comparison,'quarantined_post_delisting_keys':quarantined,
                'tasks':[self._task(t['task_id']) for t in self.plan['tasks']], 'raw_references':references,
                'stopped_reason':stopped,'new_business_calls':self.store.used()-self.started,'used_business_calls':self.store.used(),'research_ready':False}
            if stopped is None and frames and aliases:result['quarantined_verified_alias_keys']=aliases
        path=immutable_report(self.settings,'history_union_bridge_result',result)
        return result|{'report_reference':file_reference(self.settings,path)}
