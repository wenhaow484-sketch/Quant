"""任务图外壳：现有月执行器/桥接/Mart，串行、哈希绑定、失败暂停。"""
from contextlib import contextmanager, ExitStack, closing
from .infra.database import catalog_connection
import json

import duckdb
import pandas as pd

from .bulk_month import load_month_plan
from .infra.hashing import fingerprint
from .bulk_month_dataset import build_month_candidate
from .bulk_month_storage import publish_month_candidate
from .collection_budget import CollectionBudget,calls_remaining
from .config import within_root
from .cross_storage import core_reference,build_selected_mart,publish_cross_month
from .history_bridge import make_union_bridge,UnionBridgeSession
from .history_plan import validate_history_plan,validate_core_evidence,month_dependencies
from .infra.artifacts import utc_now
from .locking import exclusive_file_lock
from .market_cache import choose_month_caches,combined_calendar
from .market_month import make_market_plan, save_market_plan, run_market_month
from .infra.artifacts import read_json_reference, immutable_report, file_reference
from .provider import ProviderError


class HistoryBlocked(ValueError):pass


def history_catalog(settings,plan):return within_root(settings.state,plan['history_id']+'.duckdb')


def validate_pool(settings,plan,pool):
    review=read_json_reference(settings,plan['pool_review']);issues=[]
    if review['confirmed_omitted_security_days']:issues.append('confirmed_pool_omission')
    for alert in plan['identity_alerts']:
        old=alert.get('previous_code');day=pd.Timestamp(alert['effective_date'])
        if (pool.stock_code.eq(alert['stock_code'])&pool.trade_date.lt(day)).any():issues.append('confirmed_code_backfill')
        if old and (pool.stock_code.eq(old)&pool.trade_date.ge(day)).any():issues.append('obsolete_code_after_change')
    for fact in review['facts_used']:
        if fact['kind'] in ('listed','delisted'):
            outside=pool.trade_date.lt(fact['date']) if fact['kind']=='listed' else pool.trade_date.ge(fact['date'])
            if (pool.stock_code.eq(fact['stock_code'])&outside).any():issues.append('confirmed_lifecycle_conflict')
    if issues:raise HistoryBlocked(','.join(sorted(set(issues))))


class HistoryStore:
    def __init__(self,settings,plan,con):
        self.settings,self.plan,self.con=settings,plan,con
        con.execute('CREATE TABLE IF NOT EXISTS history_plan(identity VARCHAR PRIMARY KEY,fingerprint VARCHAR)')
        old=con.execute('SELECT fingerprint FROM history_plan WHERE identity=?',[plan['history_id']]).fetchone()
        if old and old[0]!=plan['fingerprint']:raise ValueError('全局历史计划已冻结，不可重置来源/预算')
        con.execute('INSERT INTO history_plan VALUES (?,?) ON CONFLICT DO NOTHING',[plan['history_id'],plan['fingerprint']])
        con.execute('CREATE TABLE IF NOT EXISTS history_jobs(job_id VARCHAR PRIMARY KEY,state VARCHAR,payload VARCHAR,reason VARCHAR)')
        con.execute('CREATE TABLE IF NOT EXISTS history_months(period VARCHAR PRIMARY KEY,selection VARCHAR)')
        con.execute('CREATE TABLE IF NOT EXISTS history_calendars(year VARCHAR PRIMARY KEY,reference_json VARCHAR)')
        con.execute('CREATE TABLE IF NOT EXISTS history_events(created_at VARCHAR,event_json VARCHAR)')
        for year,reference in plan['seeds'].get('calendars',{}).items():self.bind_calendar(year,reference)
        for job in plan['tasks']:
            reused=job.get('reuse') if job['kind'] in ('month','mart') else None
            con.execute('INSERT INTO history_jobs VALUES (?,?,?,NULL) ON CONFLICT DO NOTHING',
                        [job['job_id'],'REUSED' if reused else 'PENDING',json.dumps(reused or {})])
            if job['kind']=='month' and reused:con.execute('INSERT INTO history_months VALUES (?,?) ON CONFLICT DO NOTHING',[job['period'],json.dumps(reused)])
        for selection in self.selections().values():validate_core_evidence(settings,selection['core_reference'])

    def bind_calendar(self,year,reference):
        old=self.con.execute('SELECT reference_json FROM history_calendars WHERE year=?',[year]).fetchone()
        if old and json.loads(old[0])!=reference:raise HistoryBlocked('calendar_revision_requires_new_explicit_selection')
        self.con.execute('INSERT INTO history_calendars VALUES (?,?) ON CONFLICT DO NOTHING',[year,json.dumps(reference)])

    def calendars(self):return {y:json.loads(r) for y,r in self.con.execute('SELECT year,reference_json FROM history_calendars').fetchall()}
    def selections(self):return {p:json.loads(v) for p,v in self.con.execute('SELECT period,selection FROM history_months').fetchall()}
    def jobs(self):return {j:{'state':s,'payload':json.loads(p),'reason':r} for j,s,p,r in self.con.execute('SELECT * FROM history_jobs').fetchall()}
    def set_job(self,job_id,state,payload=None,reason=None):
        if payload is None:payload=self.jobs()[job_id]['payload']
        self.con.execute('UPDATE history_jobs SET state=?,payload=?,reason=? WHERE job_id=?',[state,json.dumps(payload),reason,job_id])
    def event(self,value):self.con.execute('INSERT INTO history_events VALUES (?,?)',[utc_now(),json.dumps(value)])
    def recover(self):
        self.con.execute("UPDATE history_jobs SET state='PENDING',reason='interrupted' WHERE state='RUNNING'")
        retired={'global_budget_exhausted','campaign_budget_exhausted',
                 'budget_reserved_for_independent_checks','new_requests_not_authorized'}
        for job,current in self.jobs().items():
            if current['state']=='PAUSED' and current['reason'] in retired:
                self.set_job(job,'PENDING')
                self.event({'kind':'retired_call_gate_released','job':job,'previous_reason':current['reason']})

    def revise(self,period,selection,*,reason):
        if not reason or period not in self.selections():raise ValueError('修订需要明确原因及已有月份')
        if selection['core_reference']['period']!=period:raise ValueError('修订月份不符')
        validate_core_evidence(self.settings,selection['core_reference'])
        old=self.selections()[period]
        if old==selection:return []
        affected=[]
        for job in self.plan['tasks']:
            if job['kind']=='month':continue
            deps=job['dependencies']
            current=self.jobs()[job['job_id']]
            if job['kind']=='mart':
                actual=current['payload'].get('source_versions')
                if not actual and current['payload'].get('quality'):
                    actual=read_json_reference(self.settings,current['payload']['quality']).get('source_versions')
                if actual:deps=['month:'+r['period'] for r in actual]
            if 'month:'+period in deps:
                self.set_job(job['job_id'],'STALE',{},'explicit_Core_revision');affected.append(job['job_id'])
        self.con.execute('UPDATE history_months SET selection=? WHERE period=?',[json.dumps(selection),period])
        self.set_job('month:'+period,'COMPLETED',selection)
        self.event({'kind':'Core_revision','period':period,'old':old,'new':selection,'reason':reason,'invalidated':affected})
        return affected


class HistorySession:
    """Keep the history job lease, but release the DB before waiting on remote I/O."""

    def __init__(self, path):
        self.path = path
        self.stack = ExitStack()
        self.connection = None

    def execute(self, sql, *params):
        if self.connection is None:
            self.connection = self.stack.enter_context(catalog_connection(self.path,read_only=False))
        return self.connection.execute(sql,*params)

    def close(self):
        self.stack.close()
        self.connection = None


@contextmanager
def open_history(settings,plan):
    validate_history_plan(settings,plan)
    path=history_catalog(settings,plan);path.parent.mkdir(parents=True,exist_ok=True)
    with exclusive_file_lock(path.with_suffix('.lock')), closing(HistorySession(path)) as con:
        store=HistoryStore(settings,plan,con)
        CollectionBudget(con,history_id=plan['history_id'],catalog=path.relative_to(settings.warehouse).as_posix(),total=plan['global_budget'],max_new_calls=0)
        yield store


def execute_month(settings,store,job,guard,*,authorize,allow_http,provider_factory):
    payload=store.jobs()[job['job_id']]['payload'];period=job['period'];calendars=store.calendars()
    if payload.get('bootstrap'):
        bootstrap_ref=payload['bootstrap'];path=within_root(settings.warehouse,bootstrap_ref['path']);bootstrap=read_json_reference(settings,bootstrap_ref)
    else:
        catalogs=list(store.plan['seeds'].get('source_catalogs',[]))
        for value in store.selections().values():
            if value['core_reference']['period'][:4]!=period[:4]:continue
            relative=value['core_reference']['catalog']
            if relative not in catalogs:catalogs.append(relative)
        caches=choose_month_caches(settings,period,catalogs=catalogs,post_open=payload.get('post_open',False))
        if period[:4] in calendars:caches['calendar']=calendars[period[:4]]
        bootstrap=make_market_plan(settings,*map(int,period.split('-')),caches=caches,budget=job['month_budget'],
            version=int(job['campaign'].rsplit('_v',1)[1]),unit_contract=store.plan['seeds']['unit_contract'],
            evidence_refs=store.plan['seeds'].get('lifecycle_evidence',[]),post_open=payload.get('post_open',False))
        path=save_market_plan(settings,bootstrap);bootstrap_ref=file_reference(settings,path)
        payload=payload|{'bootstrap':bootstrap_ref};store.set_job(job['job_id'],'RUNNING',payload)
    with guard.activate([bootstrap['campaign']]):
        result=run_market_month(settings,path,max_new_calls=calls_remaining(guard.limit,guard.spent),authorize_new_requests=authorize,
            allow_http=allow_http,provider_factory=provider_factory,pool_validator=lambda p,f:validate_pool(settings,p,f),
            identity_resolution=payload.get('identity_resolution'),
            on_discovery=lambda d:store.bind_calendar(period[:4],d['calendar_reference']) if d.get('calendar_reference') else None)
    reference=result['discovery'].get('calendar_reference')
    if reference:store.bind_calendar(period[:4],reference)
    if not result.get('prices') or result['prices']['stopped_reason']:
        raise HistoryBlocked((result.get('prices') or result['discovery']).get('stopped_reason') or 'discovery_incomplete')
    price_path=result['price_plan_path'];price_plan,pool=load_month_plan(settings,price_path)
    tables,quality=build_month_candidate(settings,price_plan,pool)
    if not quality['structural_pass']:raise HistoryBlocked('monthly_financial_quality_gate')
    publication=publish_month_candidate(settings,tables,quality)
    selection={'core_reference':core_reference(settings,price_plan,publication['publication_id']),
               'price_plan':file_reference(settings,price_path),'bootstrap':bootstrap_ref}
    store.con.execute('INSERT INTO history_months VALUES (?,?) ON CONFLICT(period) DO UPDATE SET selection=excluded.selection',[period,json.dumps(selection)])
    return selection


def execute_bridge(settings,store,job,guard,*,authorize,allow_http,provider_factory,post_open=False,prior_results=()):
    selected=store.selections();left,right=job['left'],job['right'];owner=selected[right]
    parent=read_json_reference(settings,owner['price_plan']);references=[selected[p]['core_reference'] for p in (left,right)]
    calendars=list({fingerprint(store.calendars()[p[:4]]):store.calendars()[p[:4]] for p in (left,right)}.values())
    priors=list(store.plan['seeds'].get('bridge_results',[]))+list(prior_results)
    priors += [v['payload']['report_reference'] for v in store.jobs().values() if v['payload'].get('report_reference') and v['payload'].get('bridge_result')]
    plan=make_union_bridge(settings,parent,references,calendars,prior_results=priors,post_open=post_open)
    plan_path=immutable_report(settings,'history_union_bridge_plan',plan)
    independent = ('bridge_jobs/'+store.plan['history_id']+'/'+parent['campaign']+'.duckdb'
                   if right in store.plan['seeds'].get('months',{}) else None)
    with guard.activate([parent['campaign']]):
        result=UnionBridgeSession(settings,parent,plan,max_new_calls=calls_remaining(guard.limit,guard.spent),
            authorize_new_requests=authorize,allow_http=allow_http,provider_factory=provider_factory).run(independent_ledger=independent)
    if not result['pass']:raise HistoryBlocked(result['stopped_reason'] or 'independent_price_conflict')
    return {'bridge_result':True,'report_reference':result['report_reference'],'plan':file_reference(settings,plan_path)}


def execute_mart(settings,store,job):
    selected=store.selections();period=job['period'];all_calendars=store.calendars()
    years={p[:4] for p in job['context_months'] if p in selected}
    calendars=[all_calendars[y] for y in sorted(years)]
    loaded=[p for p in job['context_months'] if p in selected]
    days=combined_calendar(settings,calendars,[min(loaded),max(loaded)])
    needed=month_dependencies(period,days);loaded=[p for p in needed if p in selected]
    references=[selected[p]['core_reference'] for p in loaded]
    results=[];jobs=store.jobs()
    for a,b in zip(loaded,loaded[1:]):
        item=jobs.get('bridge:'+a+':'+b)
        if not item or item['state'] not in ('COMPLETED','REUSED'):raise HistoryBlocked('required_boundary_pending')
        results.append(item['payload']['report_reference'])
    bundle=immutable_report(settings,'history_Mart_bridges',{'kind':'adjusted_bridge_bundle_v1','source_versions':references,'results':results})
    frame,quality=build_selected_mart(settings,references,days,target_period=period,bridge_reference=file_reference(settings,bundle))
    publication=publish_cross_month(settings,frame,quality,backup_before_update=True)
    return {'publication_id':publication['publication_id'],'quality':file_reference(settings,publication['quality_report']),
            'source_versions':references,'research_ready':False}


def run_history(settings,plan,*,selected_jobs=None,max_new_calls=None,authorize_new_requests=True,allow_http=True,provider_factory=None,on_job=None,post_open=False,prior_bridge_results=()):
    with open_history(settings,plan) as store:
        store.recover();guard=CollectionBudget(store.con,before_transport=store.con.close,history_id=plan['history_id'],
            catalog=history_catalog(settings,plan).relative_to(settings.warehouse).as_posix(),total=plan['global_budget'],max_new_calls=max_new_calls)
        allowed=set(selected_jobs or [j['job_id'] for j in plan['tasks']])
        if allowed-{j['job_id'] for j in plan['tasks']}:raise ValueError('授权任务不在冻结清单')
        stopped=None;done=[]
        ordered=sorted(plan['tasks'],key=lambda j:({'month':0,'bridge':1,'mart':2}[j['kind']],j['job_id']))
        for job in ordered:
            if job['job_id'] not in allowed:continue
            state=store.jobs()[job['job_id']]['state']
            if state in ('COMPLETED','REUSED'):continue
            if job['kind']=='month' and job['period'] in store.selections():
                # Core已发布但调度状态提交前崩溃：使用明确选择恢复，不为此重新认证或下载。
                store.set_job(job['job_id'],'COMPLETED',store.selections()[job['period']]);done.append(job['job_id'])
                continue
            if state=='PAUSED':stopped='paused_job:'+job['job_id']+':'+str(store.jobs()[job['job_id']]['reason']);break
            if post_open and job['kind']=='month' and max_new_calls!=0:
                current=store.jobs()[job['job_id']]
                if current['payload'].get('bootstrap'):
                    if not read_json_reference(settings,current['payload']['bootstrap']).get('post_fields'):
                        raise ValueError('旧字段计划已冻结，须另做受控补字段计划，不能原地变更')
                elif not current['payload'].get('post_open'):
                    store.set_job(job['job_id'],current['state'],current['payload']|{'post_open':True})
            if any(store.jobs()[d]['state'] not in ('COMPLETED','REUSED') for d in job['dependencies']):continue
            if max_new_calls==0 and job['kind'] in ('month','bridge'):continue
            store.set_job(job['job_id'],'RUNNING')
            try:
                if job['kind']=='month':payload=execute_month(settings,store,job,guard,authorize=authorize_new_requests,allow_http=allow_http,provider_factory=provider_factory)
                elif job['kind']=='bridge':payload=execute_bridge(settings,store,job,guard,authorize=authorize_new_requests,allow_http=allow_http,provider_factory=provider_factory,post_open=post_open,prior_results=prior_bridge_results)
                else:payload=execute_mart(settings,store,job)
                if on_job:on_job(job,payload)
                store.set_job(job['job_id'],'COMPLETED',payload);done.append(job['job_id'])
            except (HistoryBlocked,ProviderError,ValueError,OSError,duckdb.Error) as exc:
                reason=exc.category if isinstance(exc,ProviderError) else str(exc)
                resumable=reason in ('global_run_call_limit','run_call_limit','client_daily_limit','client_rate_limit','client_cooldown','rate_limit','retry_window')
                store.set_job(job['job_id'],'PENDING' if resumable else 'PAUSED',reason=reason);stopped=job['job_id']+':'+reason;break
        return {'history_id':plan['history_id'],'global_used':guard.used(),'global_budget':plan['global_budget'],'budget_enforced':False,
                'new_business_calls':guard.spent,'completed_this_run':done,'stopped_reason':stopped,'jobs':store.jobs(),'research_ready':False}


def resume_history(settings,plan,job_id,*,retry_task=None,identity_resolution=None):
    """核实异常后的有限恢复；保留全部调用、attempt次数与质量失败Raw。"""
    from .bulk_month import month_settings
    from .bulk_tasks import TaskStore,MAX_TASK_ATTEMPTS
    from .lake import Lake
    with open_history(settings,plan) as store:
        job=next(j for j in plan['tasks'] if j['job_id']==job_id)
        if identity_resolution:
            from .identity_alias import read_resolution
            resolution=read_resolution(settings,identity_resolution);current=store.jobs()[job_id]
            if (job['kind']!='month' or resolution['period']!=job['period'] or
                read_json_reference(settings,resolution['original_price_plan'])['bootstrap']!=current['payload'].get('bootstrap')):
                raise ValueError('身份修复与月任务或原始发现计划不符')
            saved=current['payload'].get('identity_resolution')
            if saved and saved!=identity_resolution:raise ValueError('身份修复已绑定，不得覆盖证据或重置任务')
            if job['period'] in store.selections():raise ValueError('已发布月份需显式新版本，不在本次恢复范围')
            parent=read_json_reference(settings,resolution['original_price_plan'])
            with Lake(month_settings(settings,parent)) as lake:
                exists=lake.con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='month_plans'").fetchone()[0]
                if not saved and exists and lake.con.execute('SELECT count(*) FROM month_plans').fetchone()[0]:
                    raise ValueError('价格计划已绑定，不能原地替换')
            store.set_job(job_id,current['state'],current['payload']|{'identity_resolution':identity_resolution})
        if retry_task:
            if job['kind']!='month':raise ValueError('请求重试只允许明确月任务')
            parent=read_json_reference(settings,store.jobs()[job_id]['payload']['bootstrap'])
            with Lake(month_settings(settings,parent)) as lake:
                tasks=TaskStore(lake,parent['campaign'],parent['budget']);task=next(t for t in tasks.tasks() if t['task_id']==retry_task)
                if task['raw_batch_id'] or task['attempts']>=MAX_TASK_ATTEMPTS or task['category'] not in ('interface_exception','network_or_timeout','interrupted','rate_limit'):
                    raise ValueError('不得重试已有Raw、金融质量错误或超限任务')
                tasks.mark(retry_task,'RETRY',category='explicit_history_resume')
        store.set_job(job_id,'PENDING',reason='explicit_resume')
        store.event({'kind':'explicit_resume','job':job_id,'retry_task':retry_task,'budgets_not_reset':True})
        return {'resumed':job_id,'new_business_calls':0}
