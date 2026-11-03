"""通用月的发现计划、历史分母冻结与既有月价格执行器衔接。"""
from contextlib import ExitStack
from dataclasses import asdict
import json
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_capacity import AdaptiveBatchPolicy,PRICE_METHODS,capacity_task,load_batch_policy
from .bulk_capacity_runner import CapacitySession,StopCapacity
from .bulk_dataset import DELISTINGS,IDENTITY_ALERTS
from .bulk_month import (fingerprint,month_settings,month_campaign,read_reference,task_quality,
                         read_pool_review,validate_month_scope)
from .bulk_month_runner import MonthSession,month_lock
from .bulk_quality import validate_response
from .bulk_tasks import TaskStore,monthly_quote_tasks,task_spec,POST_OPEN_FIELDS,POST_OPEN_VERIFIED_BATCH
from .bulk_universe_review import review_status_matrices
from .config import within_root
from .interface_probe import PandaDataProbeProvider
from .lake import Lake,json_new,parquet_new,sha256,request_key
from .market_cache import read_evidence,evidence_id,calendar_days
from .market_period import month_period,month_bounds,market_days
from .provider import ProviderError
from .collection_budget import calls_remaining
from .research_cache import _observations,calendar_from_cache
from .research_dataset import build_universe

POLICY='shsz-market-month-candidate-v1'


def immutable_report(settings,prefix,value):
    path=settings.reports/(prefix+'_'+fingerprint(value)+'.json')
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8'))!=value:raise ValueError('内容指纹冲突')
    else:json_new(path,value)
    return path


def file_reference(settings,path):
    path=Path(path).resolve()
    if not path.is_relative_to(settings.warehouse):raise ValueError('来源越出warehouse')
    return {'path':path.relative_to(settings.warehouse).as_posix(),'sha256':sha256(path)}


def read_json_reference(settings,reference):
    path=within_root(settings.warehouse,reference['path'])
    if sha256(path)!=reference['sha256']:raise ValueError('来源JSON哈希不符')
    return json.loads(path.read_text(encoding='utf-8'))


def read_lifecycle_facts(settings,reference):
    """复用已核验旧增补的官方事实；补来源身份，不改原事实或原文件。"""
    value=read_json_reference(settings,reference);facts=[]
    for index,original in enumerate(value.get('facts_used',[])):
        fact=dict(original)
        verification=fact.get('source_verified')
        # 已发布旧增补使用法定披露来源说明，不是布尔字段；只适配已观察的这一形态。
        verified_legacy=(verification is True or (isinstance(verification,str) and
            verification.startswith('issuer_disclosure_') and 'statutory_information_platform' in verification))
        if (not fact.get('evidence_id') and value.get('kind')=='month_lifecycle_addendum_v1' and
            verified_legacy and fact.get('kind') in ('listed','delisted') and
            fact.get('source_url','').startswith('https://') and fact.get('evidence_note') and fact.get('date')):
            if pd.isna(pd.Timestamp(fact['date'])):raise ValueError('生命周期事实日期不合法')
            fact['evidence_id']='month_lifecycle_addendum_sha256:'+reference['sha256']+':fact:'+str(index)
            fact['evidence_reference']=dict(reference)
        if not fact.get('evidence_id') or not fact.get('source_url'):
            raise ValueError('生命周期事实缺少来源证据')
        facts.append(fact)
    return facts


def _seal(value):
    return value|{'fingerprint':fingerprint(value)}


def make_market_plan(settings,year,month,*,caches,budget=100,version=1,unit_contract,
                     evidence_refs=(),measurement=None,batch_policy=None,post_open=False,reuse_identity_alias_cache=False):
    period=month_period(year,month)
    if type(budget) is not int or not 1<=budget<=1_000_000 or type(version) is not int or version<1:
        raise ValueError('非法campaign版本/业务总预算')
    policy=batch_policy or load_batch_policy(settings)
    for reference in evidence_refs:read_json_reference(settings,reference)
    if unit_contract.get('verified') is not True or not unit_contract.get('evidence'):
        raise ValueError('必须显式沿用有证据的候选单位契约')
    plan={'kind':'market_month_bootstrap_v1','campaign':'market_'+period.replace('-','')+f'_v{version}',
        'period':period,'budget':budget,'policy_version':POLICY,'batch_policy':asdict(policy),
        'caches':caches,'lifecycle_evidence':list(evidence_refs),'unit_contract':unit_contract,
        'identity_alerts':IDENTITY_ALERTS,'known_delistings':DELISTINGS,
        'measurement':measurement,'execution_authorized':False,'research_ready':False}
    if type(post_open) is not bool:raise ValueError('post_open须为明确布尔配置')
    if post_open:plan['post_fields']=list(POST_OPEN_FIELDS)
    if type(reuse_identity_alias_cache) is not bool:raise ValueError('身份别名缓存选项须为布尔')
    if reuse_identity_alias_cache:plan['reuse_identity_alias_cache']=True
    reference=caches.get('calendar')
    if reference:
        days=market_days(calendar_days(settings,reference,period),period)
        if len(days)==0:raise ValueError('指定历史月没有开市日')
        plan['calendar']=[d.strftime('%Y%m%d') for d in days]
        plan['batch_size']=policy.size_for_sessions(len(days))
        plan['discovery_tasks']=discovery_tasks(plan,days)
    else:
        plan['calendar']=None;plan['batch_size']=None
        plan['discovery_tasks']=[calendar_task(plan)]
    new_discovery=sum(t['task_id'] not in discovery_cache_map(plan) for t in plan['discovery_tasks'])
    # budget仅保留历史规划数，不限制当前发现或独立核验调用。
    return _seal(plan)


def calendar_task(plan):
    year=plan['period'][:4]
    return task_spec('get_trade_cal',{'start_date':year+'0101','end_date':year+'1231','exchange':'SH'},
                     expected_context={'campaign':plan['campaign'],'stage':'calendar'},priority=0)


def discovery_tasks(plan,days):
    context={'campaign':plan['campaign'],'period':plan['period'],'stage':'discovery'}
    selected=[];covered=set()
    for ref in plan['caches'].get('trade',[]):
        dates=ref['params']['date'];dates=[dates] if isinstance(dates,str) else dates
        if covered.intersection(dates):raise ValueError('发现缓存存在重复日期')
        covered.update(dates)
        selected.append(task_spec('get_trade_list',ref['params'],expected_dates=dates,expected_context=context,priority=1))
    requested=[d.strftime('%Y%m%d') for d in days]
    if not covered.issubset(requested):raise ValueError('缓存T含月交易日历外日期')
    remaining=[d for d in requested if d not in covered]
    for offset in range(0,len(remaining),3):
        dates=remaining[offset:offset+3]
        selected.append(task_spec('get_trade_list',{'date':dates,'exchange':'SH'},expected_dates=dates,
                                 expected_context=context,priority=1))
    start,end=month_bounds(plan['period'])
    for method in ('get_suspended_list','get_st_list'):
        selected.append(task_spec(method,{'start_date':start,'end_date':end},expected_dates=requested,
                                  expected_context=context,priority=2))
    return selected


def discovery_cache_map(plan):
    result={}
    for task in plan['discovery_tasks']:
        for ref in plan['caches'].get('trade',[])+plan['caches'].get('states',[]):
            if task['method']==ref['method'] and task['params']==ref['params']:result[task['task_id']]=ref
    return result


def save_market_plan(settings,plan):
    return immutable_report(settings,'market_month_plan',plan)


def load_market_plan(settings,path):
    path=Path(path).resolve()
    if not path.is_relative_to(settings.reports):raise ValueError('计划必须在reports中')
    plan=json.loads(path.read_text(encoding='utf-8'))
    if (plan.get('kind')!='market_month_bootstrap_v1' or
            plan.get('fingerprint')!=fingerprint({k:v for k,v in plan.items() if k!='fingerprint'}) or
            path.stem!='market_month_plan_'+fingerprint(plan) or
            plan.get('execution_authorized') is not False or plan.get('research_ready') is not False):
        raise ValueError('通用月发现计划身份不符')
    month_campaign(plan);month_period(plan['period']);AdaptiveBatchPolicy(**plan['batch_policy'])
    if 'post_fields' in plan and plan['post_fields']!=POST_OPEN_FIELDS:raise ValueError('未声明的后复权字段契约')
    if 'reuse_identity_alias_cache' in plan and plan['reuse_identity_alias_cache'] is not True:raise ValueError('未声明的身份别名缓存政策')
    if type(plan['budget']) is not int or not 1<=plan['budget']<=1_000_000:raise ValueError('非法总预算')
    for reference in plan['lifecycle_evidence']:read_json_reference(settings,reference)
    for name in ('trade','prices','states'):
        for reference in plan['caches'].get(name,[]):read_evidence(settings,reference)
    if plan['caches'].get('calendar'):
        days=market_days(calendar_days(settings,plan['caches']['calendar'],plan['period']),plan['period'])
        if plan['calendar']!=[d.strftime('%Y%m%d') for d in days] or plan['discovery_tasks']!=discovery_tasks(plan,days):
            raise ValueError('计划日历或发现任务已改变')
    elif plan['discovery_tasks']!=[calendar_task(plan)]:raise ValueError('日历发现任务已改变')
    return plan


def validate_discovery_scope(method,params,plan):
    start,end=month_bounds(plan['period']);request_key(method,params)
    if method=='get_trade_cal':
        if params!=calendar_task(plan)['params']:raise ProviderError('outside_market_month_scope')
    elif method=='get_trade_list':
        days=params.get('date',[]);days=[days] if isinstance(days,str) else days
        if (set(params)!={'date','exchange'} or params['exchange']!='SH' or not 1<=len(days)<=3 or
                len(set(days))!=len(days) or not all(start<=d<=end for d in days)):
            raise ProviderError('outside_market_month_scope')
    elif method in ('get_suspended_list','get_st_list'):
        if params!={'start_date':start,'end_date':end}:raise ProviderError('outside_market_month_scope')
    else:raise ProviderError('outside_market_month_scope')


class DiscoveryProvider(PandaDataProbeProvider):
    def __init__(self,settings,plan,*,allow_http=True,remaining=None):
        super().__init__(settings,allow_http=allow_http)
        self.plan=plan;self.max_calls=None;self.timeout=45;self._approved=set()

    def approve(self,task):
        validate_discovery_scope(task['method'],task['params'],self.plan)
        self._approved.add(request_key(task['method'],task['params']))

    def fetch(self,method,params):
        validate_discovery_scope(method,params,self.plan)
        return super().fetch(method,params)


class DiscoverySession(CapacitySession):
    def __init__(self,settings,plan,*,authorize_new_requests=True,**kwargs):
        super().__init__(settings,pd.DataFrame(columns=['stock_code','trade_date']),
            plan|{'tasks':plan['discovery_tasks']},**kwargs)
        self.plan=plan;self.campaign=plan['campaign'];self.budget=plan['budget']
        self.authorize_new_requests=True
        self.references=discovery_cache_map(plan)

    def _make_provider(self):
        return self.provider_factory() if self.provider_factory else DiscoveryProvider(self.settings,self.plan,
            allow_http=self.allow_http)

    def _before_request(self,task):
        validate_discovery_scope(task['method'],task['params'],self.plan)

    def _raw_metadata(self,identifier,metrics):
        return {'bulk_task_id':identifier,'market_campaign':self.campaign,
                'bootstrap_fingerprint':self.plan['fingerprint'],'network_metrics':metrics}

    def _quality(self,task,frame):
        if task['method']=='get_trade_cal':
            try:
                calendar_from_cache([(frame,{'params':task['params'],'evidence_id':'calendar-check',
                    'fetched_at':'2000-01-01T00:00:00Z'})],required_range=month_bounds(self.plan['period']))
                return {'pass':True,'rows':len(frame),'findings':[]}
            except ValueError:return {'pass':False,'rows':len(frame),'findings':[{'check':'incomplete_market_calendar','severity':'ERROR','count':1}]}
        result=validate_response(task['method'],task['params'],task['expected'],frame)
        for finding in result['findings']:
            if finding['check']=='exact_duplicate_rows':finding['severity']='ERROR'
        result['pass']=not any(f['severity']=='ERROR' for f in result['findings'])
        return result

    def _one(self,identifier):
        if identifier not in self.references:return super()._one(identifier)
        ref=self.references[identifier];frame,meta=read_evidence(self.settings,ref)
        task=self._task(identifier)
        if meta['method']!=task['method'] or meta['params']!=task['params']:raise ValueError('发现缓存调用不符')
        quality=self._quality(task,frame)
        if not quality['pass']:raise StopCapacity('cached_discovery_quality')
        self.store.mark(identifier,'COMPLETED',category='reused_reference',quality=quality)
        return frame,True

    def _reference(self,task):
        if task['task_id'] in self.references:return self.references[task['task_id']]
        record=self._record_for(self._task(task['task_id']))
        if not record:raise ValueError('发现任务缺少已完成Raw')
        return {'kind':'lake','record':record,'method':task['method'],'params':task['params'],
                'source_catalog':self.lake.settings.catalog.relative_to(self.settings.warehouse).as_posix()}

    def run(self):
        with month_lock(self.settings,self.plan),Lake(month_settings(self.settings,self.plan)) as lake,ExitStack() as stack:
            self.lake,self.stack=lake,stack;con=lake.con
            con.execute('CREATE TABLE IF NOT EXISTS market_bootstrap(campaign VARCHAR PRIMARY KEY,plan_hash VARCHAR,plan_json VARCHAR)')
            prior=con.execute('SELECT plan_hash FROM market_bootstrap WHERE campaign=?',[self.campaign]).fetchone()
            if prior and prior[0]!=self.plan['fingerprint']:raise ValueError('campaign已绑定发现计划，禁止重置预算/来源')
            con.execute('INSERT INTO market_bootstrap VALUES (?,?,?) ON CONFLICT DO NOTHING',
                        [self.campaign,self.plan['fingerprint'],json.dumps(self.plan,sort_keys=True)])
            self.store=TaskStore(lake,campaign=self.campaign,budget=self.budget);self.store.recover()
            self.store.register(self.plan['discovery_tasks']);self.started=self.store.used()
            stopped=None;refs=[];calendar_ref=self.plan['caches'].get('calendar');days=None
            try:
                if calendar_ref is None:
                    task=calendar_task(self.plan);frame,passed=self._one(task['task_id'])
                    if not passed:raise StopCapacity('calendar_quality_failed')
                    calendar_ref=self._reference(task)
                days=market_days(calendar_days(self.settings,calendar_ref,self.plan['period']),self.plan['period'])
                if not len(days):raise StopCapacity('empty_market_calendar')
                tasks=discovery_tasks(self.plan,days)
                self.references.update(discovery_cache_map(self.plan|{'discovery_tasks':tasks}))
                self.store.register(tasks);self.tasks.update({t['task_id']:t for t in tasks})
                for task in tasks:
                    frame,passed=self._one(task['task_id'])
                    if not passed:raise StopCapacity('discovery_quality_failed')
                    refs.append(self._reference(task))
            except (StopCapacity,ProviderError) as exc:
                stopped=exc.category if isinstance(exc,ProviderError) else str(exc)
            return self.store.summary()|{'new_business_calls':self.store.used()-self.started,
                'stopped_reason':stopped,'references':refs,'calendar_reference':calendar_ref,
                'calendar':[] if days is None else [d.strftime('%Y%m%d') for d in days],
                'events':self.events,'discovery_complete':stopped is None}


def freeze_market_pool(settings,bootstrap,discovery):
    if not discovery['discovery_complete']:raise ValueError('发现任务尚未完整')
    observations={'get_trade_list':[],'get_suspended_list':[],'get_st_list':[]}
    states={};state_refs=[]
    for ref in discovery['references']:
        frame,meta=read_evidence(settings,ref);method=meta['method']
        columns={'get_trade_list':[],'get_suspended_list':['is_suspended'],'get_st_list':['is_st']}[method]
        observations[method].append(_observations(frame,meta|{'evidence_id':evidence_id(ref)},columns))
        if method!='get_trade_list':states[method]=frame;state_refs.append(ref)
    days=pd.to_datetime(discovery['calendar'])
    coverage=pd.DataFrame({'trade_date':days,'trade_market_response':True,'suspended_market_response':True})
    pool=build_universe(*(pd.concat(observations[m],ignore_index=True) for m in observations),coverage,
                        identity_alerts=bootstrap['identity_alerts'])
    if set(pool.trade_date)!=set(days) or pool.empty:raise ValueError('历史T∪S分母没有覆盖全部市场交易日')
    facts=[]
    for ref in bootstrap['lifecycle_evidence']:facts.extend(read_lifecycle_facts(settings,ref))
    extra,review=review_status_matrices(pool,states['get_suspended_list'],states['get_st_list'],facts,period=bootstrap['period'],allow_outside_key_differences=True)
    if any(v['missing_frozen_keys'] for v in review['matrices'].values()) or pool.membership_overlap.any():
        raise ValueError('市场状态缺候选键或T与停牌冲突')
    folder=within_root(settings.reports,'market_pool/'+bootstrap['campaign'])
    digest=fingerprint({'bootstrap':bootstrap['fingerprint'],'references':discovery['references'],
                        'calendar':discovery['calendar']})
    pool_path=folder/(digest+'_universe.parquet');extra_path=folder/(digest+'_status_difference.parquet')
    for path,frame in ((pool_path,pool),(extra_path,extra)):
        if not path.exists():parquet_new(frame,path)
        else:
            with duckdb.connect() as con:saved=con.execute('SELECT * FROM read_parquet(?,hive_partitioning=false)',[str(path)]).fetchdf()
            pd.testing.assert_frame_equal(saved,frame,check_dtype=False,check_exact=True)
    source={'pool_path':pool_path.relative_to(settings.warehouse).as_posix(),'pool_sha256':sha256(pool_path),
            'expected_rule':'historical_T_union_S_true_v1','discovery_references':discovery['references']}
    review.update(source=source,classified_keys=file_reference(settings,extra_path),research_ready=False)
    review_path=immutable_report(settings,'market_universe_review',review)
    return pool,source,file_reference(settings,review_path),state_refs


def make_market_price_plan(settings,bootstrap,discovery,bootstrap_path,*,identity_resolution=None):
    pool,source,review_ref,state_refs=freeze_market_pool(settings,bootstrap,discovery)
    identity_prices=[]
    if identity_resolution:
        from .identity_alias import derive_market_pool
        pool,source,review_ref,identity_prices=derive_market_pool(settings,bootstrap,pool,source,review_ref,state_refs,identity_resolution)
    policy=AdaptiveBatchPolicy(**bootstrap['batch_policy']);days=pd.to_datetime(discovery['calendar'])
    start,end=month_bounds(bootstrap['period']);reuse=[];tasks=[];roles={}
    cached_by_method={method:set() for method in PRICE_METHODS}
    for ref in state_refs+bootstrap['caches'].get('prices',[])+identity_prices:
        method=ref['method'];task=capacity_task(method,ref['params'],source)
        frame,_=read_reference(settings,ref)
        if method==PRICE_METHODS[1] and bootstrap.get('post_fields') and (ref['params'].get('fields')!=bootstrap['post_fields'] or 'open' not in frame):continue
        if method in PRICE_METHODS:
            symbols=set(task['params']['symbol'])
            pool_symbols=set(pool.stock_code);extra=symbols-pool_symbols
            if extra:
                from .identity_alias import OLD,ALIAS
                if not (bootstrap.get('reuse_identity_alias_cache') and identity_resolution and extra=={ALIAS} and OLD in pool_symbols):continue
            symbols&=pool_symbols
            if not symbols:continue
            if symbols & cached_by_method[method]:continue
            if not task_quality(task,pool,frame)['pass']:raise ValueError('既有月价格缓存与新历史分母不符')
            cached_by_method[method].update(symbols)
        if not task_quality(task,pool,frame)['pass']:raise ValueError('月状态缓存不完整')
        tasks.append(task);roles[task['task_id']]='cache';reuse.append(ref|{'task_id':task['task_id']})
    roots={};comparison_roots={};validation=[]
    for method in PRICE_METHODS:
        remaining=pool.loc[~pool.stock_code.isin(cached_by_method[method])]
        quotes=monthly_quote_tasks(remaining,days,batch_size=policy.maximum_size,start=start,end=end,
                                    method=method,batch_policy=policy,expected_context=source,post_open=bool(bootstrap.get('post_fields')))
        tasks.extend(quotes);roles.update({t['task_id']:'price' for t in quotes});roots[method]=[t['task_id'] for t in quotes]
        comparison_roots[method]=roots[method]+[r['task_id'] for r in reuse if r['method']==method]
        # 每主体批最多10个锚点，覆盖每个批次；无主体时核验已缓存代码。
        anchors=sorted({s for t in quotes for s in sorted(t['params']['symbol'],key=fingerprint)[:10]})
        if not anchors:anchors=sorted(set(pool.stock_code),key=fingerprint)[:50]
        partial=set(pool.groupby('stock_code').size().loc[lambda c:c.lt(len(days))].index)
        flagged=set(pool.loc[pool.is_st.eq(True)|pool.is_suspended.eq(True),'stock_code'])
        critical=sorted((partial|flagged|set(bootstrap['known_delistings']))&set(pool.stock_code))[:40]
        anchors=sorted(set(anchors)|set(critical))
        groups=[anchors[i:i+POST_OPEN_VERIFIED_BATCH] for i in range(0,len(anchors),POST_OPEN_VERIFIED_BATCH)] if method==PRICE_METHODS[1] and bootstrap.get('post_fields') else [anchors]
        for group in groups:
            check=capacity_task(method,{'symbol':group,'start_date':start,'end_date':end,
                'fields':[] if method==PRICE_METHODS[0] else bootstrap.get('post_fields',['symbol','date','close']),'indicator':'','st':True},
                source,revision='market-month-independent-check-v1')
            tasks.append(check);roles[check['task_id']]='validation';validation.append(check['task_id'])
    plan={k:bootstrap[k] for k in ('campaign','period','budget','policy_version','batch_policy','unit_contract','identity_alerts','known_delistings')}
    if bootstrap.get('post_fields'):plan['post_fields']=bootstrap['post_fields']
    if bootstrap.get('reuse_identity_alias_cache'):plan['reuse_identity_alias_cache']=True
    plan.update(kind='market_month_prices_v1',source=source,pool_review=review_ref,
        bootstrap=file_reference(settings,bootstrap_path),calendar=discovery['calendar'],
        calendar_reference=discovery['calendar_reference'],calendar_source={'reference':discovery['calendar_reference']},
        batch_size=policy.size_for_sessions(len(days)),
        expected_security_days=len(pool),historical_stock_count=int(pool.stock_code.nunique()),
        tasks=tasks,roles=roles,reuse=reuse,price_roots=roots,comparison_roots=comparison_roots,validation_tasks=validation,
        cached_price_symbols=sorted(set.union(*cached_by_method.values())),
        remaining_price_symbols=sorted(set(pool.stock_code)-set.intersection(*cached_by_method.values())),
        execution_authorized=False,research_ready=False)
    return _seal(plan),pool


def load_market_price_plan(settings,path):
    path=Path(path).resolve()
    if not path.is_relative_to(settings.reports):raise ValueError('价格计划必须在reports内')
    plan=json.loads(path.read_text(encoding='utf-8'))
    if (plan.get('kind')!='market_month_prices_v1' or plan['fingerprint']!=fingerprint({k:v for k,v in plan.items() if k!='fingerprint'})
            or path.stem!='market_month_prices_'+fingerprint(plan) or plan.get('execution_authorized') is not False
            or plan.get('research_ready') is not False):raise ValueError('价格计划身份不符')
    month_campaign(plan);bootstrap=read_json_reference(settings,plan['bootstrap'])
    if any(plan[k]!=bootstrap[k] for k in ('campaign','period','budget','batch_policy','unit_contract')):
        raise ValueError('价格计划越出发现计划边界')
    if plan.get('reuse_identity_alias_cache')!=bootstrap.get('reuse_identity_alias_cache'):
        raise ValueError('只读身份缓存政策与冻结发现计划不符')
    days=market_days(calendar_days(settings,plan['calendar_reference'],plan['period']),plan['period'])
    if plan['calendar']!=[d.strftime('%Y%m%d') for d in days]:raise ValueError('价格计划日历不符')
    source=plan['source'];pool_path=within_root(settings.warehouse,source['pool_path'])
    if sha256(pool_path)!=source['pool_sha256']:raise ValueError('历史池文件哈希不符')
    with duckdb.connect() as con:pool=con.execute('SELECT * FROM read_parquet(?,hive_partitioning=false)',[str(pool_path)]).fetchdf()
    if len(pool)!=plan['expected_security_days'] or pool.stock_code.nunique()!=plan['historical_stock_count']:
        raise ValueError('冻结历史分母不符')
    if source.get('identity_resolution'):
        from .identity_alias import read_resolution,canonical_pool
        resolution=read_resolution(settings,source['identity_resolution'])
        if resolution['period']!=plan['period'] or resolution['original_source']!=source.get('original_source'):
            raise ValueError('派生身份池来源不符')
        original=resolution['original_source']
        with duckdb.connect() as con:before=con.execute('SELECT * FROM read_parquet(?,hive_partitioning=false)',[str(within_root(settings.warehouse,original['pool_path']))]).fetchdf()
        try:pd.testing.assert_frame_equal(pool,canonical_pool(before,resolution,source['identity_resolution']),check_dtype=False,check_exact=True)
        except AssertionError:raise ValueError('派生身份池内容不符') from None
    review=read_pool_review(settings,plan['pool_review'],period=plan['period'])
    if review['source']!=source:raise ValueError('差异审查属于其他历史池')
    for task in plan['tasks']:
        validate_month_scope(task['method'],task['params'],set(pool.stock_code),allow_status=plan['roles'][task['task_id']]=='cache',plan=plan,
            cached_identity_alias=plan['roles'][task['task_id']]=='cache')
        if task!=task_spec(task['method'],task['params'],expected_context=source,priority=task['priority'],revision=task['revision']):
            raise ValueError('价格任务身份不符')
    return plan,pool


def run_market_month(settings,path,*,max_new_calls=None,authorize_new_requests=True,allow_http=True,provider_factory=None,on_progress=None,lifecycle_evidence=None,pool_validator=None,on_discovery=None,identity_resolution=None):
    plan=load_market_plan(settings,path)
    discovery=DiscoverySession(settings,plan,max_new_calls=max_new_calls,authorize_new_requests=authorize_new_requests,
        allow_http=allow_http,provider_factory=provider_factory,on_progress=on_progress).run()
    if on_discovery is not None:on_discovery(discovery)
    result={'campaign':plan['campaign'],'discovery':discovery,'new_business_calls':discovery['new_business_calls'],
            'execution_authorized':False,'research_ready':False}
    if discovery['discovery_complete']:
        prices,pool=make_market_price_plan(settings,plan,discovery,path,identity_resolution=identity_resolution)
        price_path=immutable_report(settings,'market_month_prices',prices)
        result['price_plan_path']=str(price_path)
        if pool_validator is not None:pool_validator(prices,pool)
        if read_pool_review(settings,prices['pool_review'],period=prices['period'])['confirmed_omitted_security_days']:
            result['stopped_reason']='confirmed_universe_omission'
        else:
            remainder=calls_remaining(max_new_calls,discovery['new_business_calls'])
            run=MonthSession(settings,pool,prices,max_new_calls=remainder,authorize_new_requests=authorize_new_requests,
                allow_http=allow_http,provider_factory=provider_factory,on_progress=on_progress,
                lifecycle_evidence=lifecycle_evidence,
                policy=AdaptiveBatchPolicy(**plan['batch_policy'])).run()
            result['prices']=run;result['new_business_calls']+=run['new_business_calls']
    destination=immutable_report(settings,'market_month_run',result)
    return result|{'report_path':str(destination)}
