"""下载→不可变Raw→质量检查→任务完成；调用尝试在请求前持久记账。"""
from contextlib import ExitStack
from datetime import datetime,timedelta,timezone
import time
import uuid

from .bulk_tasks import MAX_TASK_ATTEMPTS, TaskStore, bulk_settings, runner_lock
from .bulk_provider import BulkPilotProvider, validate_pilot_scope
from .bulk_quality import validate_response
from .lake import Lake,json_new,request_key,utc_now
from .provider import ProviderError
from .collection_budget import checked_call_limit,call_limit_reached
from .research_dataset import is_shsz_ashare


def historical_members(lake,store):
    discovery=[t for t in store.tasks() if t['method']=='get_trade_list' or
               (t['method']=='get_suspended_list' and not t['params'].get('symbol'))]
    both_sources=any(t['method']=='get_trade_list' for t in discovery) and any(t['method']=='get_suspended_list' for t in discovery)
    if not both_sources or any(t['status']!='COMPLETED' for t in discovery):return None
    members=set()
    for task in discovery:
        row=lake.con.execute('SELECT * FROM raw_batches WHERE batch_id=?',[task['raw_batch_id']]).fetchone()
        frame,meta=lake.read_raw(lake._record(row))
        if task['method']=='get_suspended_list':frame=frame.loc[frame.is_suspended.eq(True)]
        for r in frame[['symbol','date']].itertuples(index=False):
            if is_shsz_ashare(r.symbol):members.add((r.symbol,str(r.date).replace('-','')))
    return members


def run_pilot_tasks(settings, tasks, *, allow_http=True, max_new_calls=None, provider_factory=None, on_saved=None):
    checked_call_limit(max_new_calls)
    for task in tasks:
        validate_pilot_scope(task['method'],task['params'])
        if 'context' in task['expected']:
            raise ValueError('原七股执行器不展开紧凑预期来源，拒绝忽略预期键')
    report={'run_id':uuid.uuid4().hex,'started_at':utc_now(),'reused':0,'calls':[],'research_ready':False}
    with runner_lock(settings),Lake(bulk_settings(settings)) as lake,ExitStack() as stack:
        store=TaskStore(lake);store.register(tasks);store.recover()
        started=store.used();provider=None;members=None
        for task in store.tasks():
            if task['status']=='FAILED':continue
            if task['retry_at'] and datetime.fromisoformat(task['retry_at'])>datetime.now(timezone.utc):continue
            record=None
            if task['raw_batch_id']:
                row=lake.con.execute('SELECT * FROM raw_batches WHERE batch_id=?',[task['raw_batch_id']]).fetchone()
                if row:record=lake._record(row)
            if record is None:
                cached=lake.cached(task['method'],task['params'])
                if cached:
                    try:
                        meta=lake.load_meta(cached)
                    except (ValueError,OSError):
                        store.mark(task['task_id'],'FAILED',category='cached_integrity');continue
                    if task['revision']=='base' or meta['provider'].get('bulk_task_id')==task['task_id']:record=cached
            if record is not None:
                try:
                    frame,meta=lake.read_raw(record)
                    if request_key(meta['method'],meta['params'])!=request_key(task['method'],task['params']):
                        raise ValueError('任务与Raw请求身份不符')
                    quality=validate_response(task['method'],task['params'],task['expected'],frame)
                except (ValueError,OSError):
                    store.mark(task['task_id'],'FAILED',category='cached_integrity');continue
                store.mark(task['task_id'],'COMPLETED' if quality['pass'] else 'FAILED',
                           category=None if quality['pass'] else 'data_quality',batch=record['batch_id'],quality=quality)
                report['reused']+=1
                continue
            # 崩溃也已经消耗一次保守预算；先恢复已登记Raw，再阻止第三次远程尝试。
            if task['attempts'] >= MAX_TASK_ATTEMPTS:
                store.mark(task['task_id'],'FAILED',category='task_attempt_limit');continue
            if call_limit_reached(max_new_calls,store.used()-started):continue
            if task['method'] in ('get_stock_daily','get_stock_daily_post'):
                if members is None:members=historical_members(lake,store)
                if members is None:
                    store.mark(task['task_id'],'PENDING',category='awaiting_historical_pool');continue
                requested=set(task['params']['symbol'])
                if not requested.issubset({s for s,d in members}) or any(
                    tuple(k) not in members for k in task['expected']['keys'] if '20230601'<=k[1]<='20230630'):
                    store.mark(task['task_id'],'FAILED',category='historical_membership_gap');continue
            store.mark(task['task_id'],'RUNNING')
            if provider is None:
                try:
                    lake.close()
                    provider=stack.enter_context(provider_factory() if provider_factory else
                        BulkPilotProvider(settings,tasks,allow_http=allow_http))
                except ProviderError as exc:
                    store.mark(task['task_id'],'FAILED',category=exc.category);report['stopped_category']=exc.category;break
            number=store.reserve(task['task_id']);tick=time.monotonic()
            try:
                lake.close()
                frame=provider.fetch(task['method'],task['params'])
                record=lake.save_raw(task['method'],task['params'],frame,
                    provider.meta|{'bulk_task_id':task['task_id']},getattr(provider,'sensitive_values',()))
                store.mark(task['task_id'],'RUNNING',batch=record['batch_id'])
                store.finish_attempt(task['task_id'],number,time.monotonic()-tick,rows=len(frame))
                if on_saved:on_saved(task,record)
                frame,meta=lake.read_raw(record)
                quality=validate_response(task['method'],task['params'],task['expected'],frame)
                store.mark(task['task_id'],'COMPLETED' if quality['pass'] else 'FAILED',
                           category=None if quality['pass'] else 'data_quality',batch=record['batch_id'],quality=quality)
                report['calls'].append({'task_id':task['task_id'],'method':task['method'],'rows':len(frame),
                                        'elapsed_seconds':time.monotonic()-tick,'quality_pass':quality['pass']})
            except ProviderError as exc:
                store.finish_attempt(task['task_id'],number,time.monotonic()-tick,category=exc.category)
                transient=exc.category in ('network_or_timeout','rate_limit') and number<MAX_TASK_ATTEMPTS
                when=(datetime.now(timezone.utc)+timedelta(seconds=min(8,2**number))).isoformat() if transient else None
                store.mark(task['task_id'],'RETRY' if transient else 'FAILED',category=exc.category,retry_at=when)
                report['calls'].append({'task_id':task['task_id'],'method':task['method'],'category':exc.category})
                if exc.category in ('authentication','permission'):report['stopped_category']=exc.category;break
            except (ValueError,OSError):
                store.mark(task['task_id'],'FAILED',category='local_validation_or_storage')
                report['calls'].append({'task_id':task['task_id'],'method':task['method'],'category':'local_validation_or_storage'})
        report.update(store.summary());report['new_business_calls']=store.used()-started
        report['completed_at']=utc_now();report['task_count']=len(store.tasks())
    path=settings.reports/('bulk_run_'+report['run_id']+'.json');json_new(path,report)
    report['report_path']=str(path)
    return report
