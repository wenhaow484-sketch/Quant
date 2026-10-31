"""冻结容量计划、持久预算、独立拆分对照及自适应回退；不发布Core/Mart。"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import time
import uuid

import duckdb
import pandas as pd

from .bulk_capacity import (CAPACITY_BUDGET, CAPACITY_CAMPAIGN, CapacityProvider,
                            PLAIN_FIELDS, capacity_plan, capacity_settings, capacity_task, expected_for,
                            load_batch_policy, load_capacity_pool, validate_capacity_scope)
from .bulk_dataset import completed_inputs
from .bulk_quality import validate_response
from .bulk_tasks import MAX_TASK_ATTEMPTS, PILOT_SYMBOLS, TaskStore, bulk_settings, runner_lock
from .lake import Lake, json_new, request_key, utc_now
from .provider import ProviderError


class StopCapacity(RuntimeError):
    pass


def canonical(frame, fields):
    out = frame[['symbol','date'] + fields].copy()
    out['date'] = pd.to_datetime(out.date.astype(str),format='mixed').dt.strftime('%Y%m%d')
    return out.drop_duplicates().set_index(['symbol','date']).sort_index()


def compare_frames(whole, pieces, fields, *, overlap_only=False):
    first, second = canonical(whole,fields), canonical(pd.concat(pieces,ignore_index=True),fields)
    if first.index.has_duplicates or second.index.has_duplicates:
        raise ValueError('对照输入存在冲突键')
    if overlap_only:
        first = first.loc[first.index.intersection(second.index)]
        second = second.reindex(first.index)
    missing, extra = second.index.difference(first.index), first.index.difference(second.index)
    common = first.index.intersection(second.index)
    differences = (first.loc[common].ne(second.loc[common]) & ~(first.loc[common].isna() & second.loc[common].isna())).any(axis=1)
    return {'pass':bool(len(common)>0 and not len(missing) and not len(extra) and not differences.any()),
            'paired_keys':len(common),'missing_from_whole':len(missing),'extra_in_whole':len(extra),
            'different_values':int(differences.sum())}


class CapacitySession:
    def __init__(self, settings, pool, plan, *, allow_http=False, max_new_calls=30, provider_factory=None,
                 on_progress=None, policy=None, on_saved=None, run_call_ceiling=30):
        if type(run_call_ceiling) is not int or run_call_ceiling < 1:
            raise ValueError('非法单次运行边界')
        if type(max_new_calls) is not int or not 0<=max_new_calls<=run_call_ceiling:
            raise ValueError('单次新增请求超出该入口运行边界')
        self.settings,self.pool,self.plan = settings,pool,plan
        self.allow_http,self.max_new_calls = allow_http,max_new_calls
        self.provider_factory,self.on_progress,self.on_saved = provider_factory,on_progress,on_saved
        self.policy = policy or load_batch_policy(settings)
        self.tasks = {t['task_id']:t for t in plan['tasks']}
        self.provider = None
        self.events = []
        self.campaign, self.budget = CAPACITY_CAMPAIGN, CAPACITY_BUDGET

    def _make_provider(self):
        return (self.provider_factory() if self.provider_factory else
                CapacityProvider(self.settings,self.plan,allow_http=self.allow_http,remaining=self.budget-self.store.used()))

    def _before_request(self, task):
        """月执行器在共用持久化请求路径之前加范围/授权及校验预算保护。"""

    def _raw_metadata(self, identifier, metrics):
        return {'bulk_task_id':identifier,'capacity_campaign':self.campaign,'network_metrics':metrics}

    def _event(self, event):
        self.events.append(event)
        if self.on_progress:
            self.on_progress(event)

    def _task(self, identifier):
        return next(t for t in self.store.tasks() if t['task_id']==identifier)

    def _check(self, name, detail):
        self.lake.con.execute('INSERT INTO capacity_checks VALUES (?,?) ON CONFLICT(check_id) DO UPDATE SET detail_json=excluded.detail_json',
                              [name,json.dumps(detail,allow_nan=False)])
        return detail['pass']

    def _record_for(self, task):
        if task['raw_batch_id']:
            row = self.lake.con.execute('SELECT * FROM raw_batches WHERE batch_id=?',[task['raw_batch_id']]).fetchone()
            if row:
                return self.lake._record(row)
        candidate = self.lake.cached(task['method'],task['params'])
        if candidate:
            meta = self.lake.load_meta(candidate)
            if task['revision']=='base' or meta['provider'].get('bulk_task_id')==task['task_id']:
                return candidate
        return None

    def _quality(self, task, frame):
        expected = expected_for(task,self.pool)
        quality = validate_response(task['method'],task['params'],expected,frame)
        quality['expected_keys'] = len(expected['keys'])
        quality['missing_key_count'] = len(quality['missing_keys'])
        quality['missing_keys'] = quality['missing_keys'][:30]
        quality['symbols_returned'] = int(frame.symbol.nunique()) if 'symbol' in frame else 0
        quality['dates_returned'] = int(frame.date.nunique()) if 'date' in frame else 0
        quality['columns'] = list(frame)
        return quality

    def _one(self, identifier):
        task = self._task(identifier)
        try:
            record = self._record_for(task)
            if record:
                frame,meta = self.lake.read_raw(record)
                if request_key(meta['method'],meta['params'])!=request_key(task['method'],task['params']):
                    raise ValueError('缓存请求身份不符')
                quality = self._quality(task,frame)
                self.store.mark(identifier,'COMPLETED' if quality['pass'] else 'FAILED',batch=record['batch_id'],
                                category=None if quality['pass'] else 'data_quality',quality=quality)
                return frame,quality['pass']
        except (ValueError,OSError):
            self.store.mark(identifier,'FAILED',category='cached_integrity')
            raise StopCapacity('cached_integrity') from None
        if task['status']=='FAILED':
            return None,False
        if task['retry_at'] and datetime.fromisoformat(task['retry_at'])>datetime.now(timezone.utc):
            raise StopCapacity('retry_window')
        if task['attempts']>=MAX_TASK_ATTEMPTS:
            self.store.mark(identifier,'FAILED',category='task_attempt_limit')
            return None,False
        if self.store.used()>=self.budget:
            raise StopCapacity('campaign_budget_exhausted')
        if self.store.used()-self.started>=self.max_new_calls:
            raise StopCapacity('run_call_limit')
        self._before_request(task)
        from .collection_budget import preflight
        preflight(self.lake.con,self.campaign)
        if self.provider is None:
            self.provider = self.stack.enter_context(self._make_provider())
        if hasattr(self.provider,'approve'):
            self.provider.approve(self.tasks[identifier])
        number = self.store.reserve(identifier)
        tick = time.monotonic()
        try:
            frame = self.provider.fetch(task['method'],task['params'])
            metrics = dict(getattr(self.provider,'last_metrics',{}))
            record = self.lake.save_raw(task['method'],task['params'],frame,
                self.provider.meta | self._raw_metadata(identifier,metrics),
                getattr(self.provider,'sensitive_values',()))
            self.store.mark(identifier,'RUNNING',batch=record['batch_id'])
            self.store.finish_attempt(identifier,number,time.monotonic()-tick,rows=len(frame))
            if self.on_saved:
                self.on_saved(task,record)
            saved,_ = self.lake.read_raw(record)
            quality = self._quality(task,saved)
            self.store.mark(identifier,'COMPLETED' if quality['pass'] else 'FAILED',batch=record['batch_id'],
                            category=None if quality['pass'] else 'data_quality',quality=quality)
            self._event({'event':'response','method':task['method'],'symbols':len(task['params'].get('symbol',[])),
                         'rows':len(frame),'quality_pass':quality['pass'],'used_business_calls':self.store.used(),
                         'response_body_bytes':metrics.get('response_body_bytes'),'sdk_seconds':metrics.get('sdk_elapsed_seconds')})
            return saved,quality['pass']
        except ProviderError as exc:
            self.store.finish_attempt(identifier,number,time.monotonic()-tick,category=exc.category)
            retryable = exc.category in ('rate_limit','client_daily_limit','client_rate_limit','client_cooldown') and number<MAX_TASK_ATTEMPTS
            retry_at = None
            if retryable:
                now = datetime.now(timezone.utc)
                if exc.category=='client_daily_limit':
                    local = now.astimezone(timezone(timedelta(hours=8)))
                    retry_at = (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc).isoformat()
                else:
                    retry_at = (now+timedelta(seconds=60)).isoformat()
            self.store.mark(identifier,'RETRY' if retryable else 'FAILED',category=exc.category,retry_at=retry_at)
            self._event({'event':'failure','category':exc.category,'used_business_calls':self.store.used()})
            if exc.category!='network_or_timeout' and exc.category!='response_size_limit':
                raise StopCapacity(exc.category) from None
            return None,False
        except (ValueError,OSError,duckdb.Error):
            self.store.finish_attempt(identifier,number,time.monotonic()-tick,category='local_validation_or_storage')
            self.store.mark(identifier,'FAILED',category='local_validation_or_storage')
            raise StopCapacity('local_validation_or_storage') from None

    def _quote(self, identifier):
        frame,passed = self._one(identifier)
        if passed:
            return frame,True
        task = self._task(identifier)
        capacity_only = task['category'] in ('network_or_timeout','response_size_limit') or (
            task['category']=='data_quality' and task['quality']['findings'] and
            all(f['check'] in ('missing_expected_keys_unexplained','missing_requested_date_groups') for f in task['quality']['findings'] if f['severity']=='ERROR'))
        chunks = self.policy.split(task['params'].get('symbol',[])) if capacity_only else []
        if not chunks:
            raise StopCapacity('unresolved_quote_quality')
        pieces,children = [],[]
        for symbols in chunks:
            child = capacity_task(task['method'],task['params'] | {'symbol':symbols},self.plan['source'])
            validate_capacity_scope(child['method'],child['params'],set(self.plan['symbols']))
            self.tasks[child['task_id']] = child
            self.store.register([child])
            children.append(child['task_id'])
            result,_ = self._quote(child['task_id'])
            pieces.append(result)
        combined = pd.concat(pieces,ignore_index=True)
        passed = self._quality(task,combined)['pass']
        self._check('fallback:'+identifier,{'pass':passed,'parent':identifier,'children':children,'larger_batches_stopped':True})
        if not passed:
            raise StopCapacity('fallback_incomplete')
        return combined,False

    def _adopt_prior_market_s(self):
        # 仅复用既有整月S(true)的精确请求，引用相同Raw，不复制或修改历史文件。
        prior_path = bulk_settings(self.settings).catalog
        if not prior_path.is_file():
            return
        for item in self.plan['market']:
            if item.get('method')!='get_suspended_list' or item['role']!='market_true':
                continue
            task = self.tasks[item['task_id']]
            if self.lake.cached(task['method'],task['params']):
                continue
            with duckdb.connect(str(prior_path),read_only=True) as prior:
                reader = object.__new__(Lake)
                reader.settings,reader.con = self.settings,prior
                record = reader.cached(task['method'],task['params'])
                if record:
                    reader.read_raw(record)
                    self.lake.con.execute('INSERT INTO raw_batches VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING',list(record.values()))

    def _execute(self):
        previous = {}
        for stage in self.plan['stages']:
            stage_direct = True
            for check in stage['checks']:
                whole,direct = self._quote(check['whole'])
                parts = [self._quote(identifier) for identifier in check['parts']]
                pieces = [frame for frame,_ in parts]
                fields = PLAIN_FIELDS if check['method']=='get_stock_daily' else ['close']
                result = compare_frames(whole,pieces,fields)
                result.update({'whole':check['whole'],'parts':check['parts'],'direct_request_passed':direct})
                self._check('stage:'+str(stage['size'])+':'+check['method'],result)
                if not result['pass']:
                    raise StopCapacity('split_comparison_failed')
                previous[check['method']] = whole
                stage_direct &= direct and all(part_direct for _,part_direct in parts)
            self._event({'event':'stage','size':stage['size'],'status':'PASS' if stage_direct else 'FALLBACK',
                         'used_business_calls':self.store.used()})
            if not stage_direct:
                raise StopCapacity('larger_batch_stopped_after_fallback')
            next_sizes = [size for size in self.plan['sizes'] if size>stage['size']]
            metrics = []
            for check in stage['checks']:
                record = self._record_for(self._task(check['whole']))
                metrics.append(self.lake.load_meta(record)['provider'].get('network_metrics',{}))
            suggestions = [self.policy.next_size(stage['size'],m.get('sdk_elapsed_seconds',0),m.get('response_body_bytes',0),allow_growth=True) for m in metrics]
            self._event({'event':'adaptive_suggestion','from_size':stage['size'],'suggested_size':min(suggestions)})
            if next_sizes:
                ratio = min(next_sizes)/stage['size']
                if any(m.get('sdk_elapsed_seconds',0)*ratio>self.policy.target_seconds or
                       m.get('response_body_bytes',0)*ratio>self.policy.target_response_bytes for m in metrics):
                    raise StopCapacity('latency_or_response_size_guard')
        for repeat in self.plan['repeats']:
            frame,direct = self._quote(repeat['task_id'])
            fields = PLAIN_FIELDS if repeat['method']=='get_stock_daily' else ['close']
            result = compare_frames(frame,[previous[repeat['method']]],fields)
            result['direct_request_passed'] = direct
            self._check('repeat:'+repeat['method'],result)
            if not result['pass'] or not direct:
                raise StopCapacity('stability_comparison_failed')
        prior = completed_inputs(self.settings)[0] if bulk_settings(self.settings).catalog.is_file() else []
        for frame,meta,_ in prior:
            if meta['method'] not in previous or len(meta['params'].get('symbol',[]))!=7 or meta['params'].get('start_date')!='20230601':
                continue
            fields = PLAIN_FIELDS if meta['method']=='get_stock_daily' else ['close']
            subset = previous[meta['method']].loc[previous[meta['method']].symbol.isin(PILOT_SYMBOLS)]
            result = compare_frames(subset,[frame],fields)
            self._check('prior_seven:'+meta['method'],result)
            if not result['pass']:
                raise StopCapacity('prior_raw_difference_requires_review')
        market_frames = {}
        for item in self.plan['market']:
            frame,passed = self._one(item['task_id'])
            market_frames[(item.get('method','get_stock_daily'),item['role'])] = (frame,passed)
        for method,field in [('get_suspended_list','is_suspended'),('get_st_list','is_st')]:
            market,complete = market_frames[(method,'market_unfiltered')]
            sample,sample_complete = market_frames[(method,'sample_unfiltered')]
            filtered,_ = market_frames[(method,'market_true')]
            if market is not None and sample is not None:
                subset = market.loc[market.symbol.isin(self.plan['symbols'][:max(self.plan['sizes'])])]
                result = compare_frames(subset,[sample],[field])
                result['market_expected_keys_complete'] = complete
                result['sample_expected_keys_complete'] = sample_complete
                self._check('market_vs_explicit:'+method,result)
            if market is not None and filtered is not None:
                result = compare_frames(market.loc[market[field].eq(True)],[filtered],[field])
                self._check('true_vs_unfiltered:'+method,result)

    def run(self):
        with runner_lock(self.settings),Lake(capacity_settings(self.settings)) as lake,ExitStack() as stack:
            self.lake,self.stack = lake,stack
            con = lake.con
            con.execute('CREATE TABLE IF NOT EXISTS capacity_campaigns(campaign VARCHAR PRIMARY KEY,plan_hash VARCHAR,plan_json VARCHAR,created_at VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS capacity_checks(check_id VARCHAR PRIMARY KEY,detail_json VARCHAR)')
            existing = con.execute('SELECT plan_hash FROM capacity_campaigns WHERE campaign=?',[CAPACITY_CAMPAIGN]).fetchone()
            if existing and existing[0]!=self.plan['fingerprint']:
                raise ValueError('本轮容量计划已冻结，不能改变输入或另起预算')
            con.execute('INSERT INTO capacity_campaigns VALUES (?,?,?,?) ON CONFLICT DO NOTHING',
                        [CAPACITY_CAMPAIGN,self.plan['fingerprint'],json.dumps(self.plan,sort_keys=True),utc_now()])
            self.store = TaskStore(lake,campaign=CAPACITY_CAMPAIGN,budget=CAPACITY_BUDGET)
            self.store.register(self.plan['tasks'])
            self.store.recover()
            self.started = self.store.used()
            self._adopt_prior_market_s()
            stopped = None
            try:
                self._execute()
            except (StopCapacity,ProviderError) as exc:
                stopped = exc.category if isinstance(exc,ProviderError) else str(exc)
            summary = self.store.summary() | {'new_business_calls':self.store.used()-self.started,
                'stopped_reason':stopped,'plan_fingerprint':self.plan['fingerprint'],'events':self.events,
                'full_month_price_execution_authorized':False,'research_ready':False}
        path = self.settings.reports / ('bulk_capacity_run_'+uuid.uuid4().hex+'.json')
        json_new(path,summary)
        return summary | {'report_path':str(path)}


def run_capacity(settings, *, sizes=(100,200,500,1000), **kwargs):
    pool,source = load_capacity_pool(settings)
    plan = capacity_plan(pool,source,sizes=sizes)
    return CapacitySession(settings,pool,plan,**kwargs).run()
