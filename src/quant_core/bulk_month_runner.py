"""六月独立campaign：复用共用单请求恢复路径，持久保存拆批树及独立核验。"""
from contextlib import ExitStack
import json
import uuid

import pandas as pd

from .bulk_capacity import PRICE_METHODS, PLAIN_FIELDS, capacity_task
from .bulk_capacity_runner import CapacitySession, StopCapacity, compare_frames
from .bulk_month import (MONTH_BUDGET, MONTH_CAMPAIGN, MonthProvider, fingerprint, month_settings, month_campaign,
                         read_reference, task_quality, validate_month_scope)
from .bulk_tasks import TaskStore, task_spec
from .lake import Lake, json_new, utc_now
from .locking import exclusive_file_lock
from .provider import ProviderError
from .market_period import is_market_plan


def month_lock(settings, plan=None):
    return exclusive_file_lock(settings.state / (month_campaign(plan)+'.lock'))


class MonthSession(CapacitySession):
    """只复用父类的单任务Raw/预算/限流恢复；月度范围、拆批与发布单独管理。"""
    def __init__(self, settings, pool, plan, *, authorize_new_requests=False, lifecycle_evidence=None, **kwargs):
        kwargs.setdefault('max_new_calls', 0)
        kwargs['run_call_ceiling'] = min(64,plan['budget'])
        super().__init__(settings, pool, plan, **kwargs)
        ceiling = 1_000_000 if is_market_plan(plan) else (14 if month_campaign(plan)==MONTH_CAMPAIGN else 100)
        if type(plan['budget']) is not int or not 1 <= plan['budget'] <= ceiling:
            raise ValueError('六月campaign预算越界')
        if self.max_new_calls and not authorize_new_requests:
            raise ValueError('真实采集需要明确授权及显式执行开关')
        self.authorize_new_requests = authorize_new_requests
        self.campaign, self.budget = month_campaign(plan), plan['budget']
        self.roles = dict(plan['roles'])
        self.suspension = None
        self.lifecycle_reference=lifecycle_evidence
        self.lifecycle_facts=[]

    def _make_provider(self):
        return (self.provider_factory() if self.provider_factory else
                MonthProvider(self.settings, self.plan, allow_http=self.allow_http,
                              remaining=self.budget-self.store.used()))

    def _raw_metadata(self, identifier, metrics):
        return {'bulk_task_id': identifier, 'month_campaign': self.campaign,
                'month_plan_hash': self.plan['fingerprint'], 'network_metrics': metrics}

    def _before_request(self, task):
        if not self.authorize_new_requests:
            raise StopCapacity('new_requests_not_authorized')
        validate_month_scope(task['method'], task['params'], set(self.pool.stock_code),plan=self.plan)
        pending_checks = sum(self._task(i)['status'] != 'COMPLETED' for i in self.plan['validation_tasks'])
        if self.roles[task['task_id']] != 'validation' and self.budget-self.store.used() <= pending_checks:
            raise StopCapacity('budget_reserved_for_independent_checks')

    def _quality(self, task, frame):
        quality = task_quality(task, self.pool, frame)
        if task['method'] == PRICE_METHODS[0] and quality['pass'] and self.suspension is not None:
            dates = pd.to_datetime(frame.date.astype(str), format='mixed').dt.strftime('%Y%m%d')
            state = pd.Series([self.suspension.get((s,d)) for s,d in zip(frame.symbol,dates)], dtype='boolean')
            flags = frame.trade_status.astype(str).reset_index(drop=True)
            conflicts = ((flags.eq('1') & state.eq(False)) | (flags.eq('0') & state.eq(True))).fillna(False)
            from .month_lifecycle import quarantined_delisting_keys
            quarantined=quarantined_delisting_keys(frame,self.pool,self.lifecycle_facts)
            excluded=conflicts&quarantined
            if excluded.any():
                quality['findings'].append({'check':'official_post_delisting_placeholder_quarantined',
                    'count':int(excluded.sum()),'severity':'WARN'})
                quality['lifecycle_evidence']=self.lifecycle_reference
            conflicts=conflicts&~quarantined
            if conflicts.any():
                quality['findings'].append({'check': 'quote_suspension_conflict', 'count': int(conflicts.sum()), 'severity': 'ERROR'})
                quality['pass'] = False
        return quality

    def _check(self, name, detail):
        self.lake.con.execute('INSERT INTO month_checks VALUES (?,?) ON CONFLICT(check_id) DO UPDATE SET detail_json=excluded.detail_json',
                              [name, json.dumps(detail, allow_nan=False)])
        return detail['pass']

    def _children(self, identifier):
        return [r[0] for r in self.lake.con.execute('SELECT child FROM month_edges WHERE parent=? ORDER BY ordinal', [identifier]).fetchall()]

    def _split(self, identifier):
        task = self._task(identifier)
        chunks = self.policy.split(task['params']['symbol'])
        if not chunks:
            raise StopCapacity('minimum_batch_incomplete')
        children = [capacity_task(task['method'], task['params'] | {'symbol': codes}, self.plan['source'],
                                 revision='month-split:' + identifier) for codes in chunks]
        # 子任务及边在首个子请求之前一起落盘；崩溃后不会重新下载父任务。
        con = self.lake.con
        con.execute('BEGIN')
        try:
            self.store.register(children)
            for ordinal, child in enumerate(children):
                con.execute('INSERT INTO month_edges VALUES (?,?,?) ON CONFLICT DO NOTHING',
                            [identifier, child['task_id'], ordinal])
            con.execute('COMMIT')
        except BaseException:
            con.execute('ROLLBACK')
            raise
        for child in children:
            self.tasks[child['task_id']] = child
            self.roles[child['task_id']] = self.roles[identifier]
        self._event({'event': 'split', 'parent': identifier, 'sizes': [len(c) for c in chunks]})

    def _resolve(self, identifier):
        task = self._task(identifier)
        children = self._children(identifier)
        if not children:
            ceiling = self.lake.con.execute("SELECT value FROM month_runtime WHERE name='maximum_batch'").fetchone()[0]
            if self.roles[identifier] == 'price' and len(task['params']['symbol']) > ceiling:
                self._split(identifier)
                children = self._children(identifier)
        if not children:
            frame, passed = self._one(identifier)
            if passed:
                return frame
            task = self._task(identifier)
            errors = [f['check'] for f in (task['quality'] or {}).get('findings', []) if f['severity'] == 'ERROR']
            capacity_only = task['category'] in ('network_or_timeout', 'response_size_limit') or (
                task['category'] == 'data_quality' and errors and
                set(errors) <= {'missing_expected_keys_unexplained', 'missing_requested_date_groups'})
            if not capacity_only or self.roles[identifier] == 'validation':
                raise StopCapacity('unresolved_month_task:' + str(task['category']))
            self._check('failed_parent:' + identifier, {'pass': False, 'category': task['category'], 'quality': task['quality']})
            ceiling = max(self.policy.minimum_size, len(task['params']['symbol']) // 2)
            self.lake.con.execute("UPDATE month_runtime SET value=least(value,?) WHERE name='maximum_batch'", [ceiling])
            self._split(identifier)
            children = self._children(identifier)
        pieces = [self._resolve(child) for child in children]
        combined = pd.concat(pieces, ignore_index=True)
        quality = self._quality(task, combined) | {'resolution': 'children', 'children': children}
        if not quality['pass']:
            raise StopCapacity('split_assembly_incomplete')
        self._check('assembled:' + identifier, quality)
        # COMPLETED在这里表示全部已验收子任务的组合；失败父Raw不作为构建输入。
        self.store.mark(identifier, 'COMPLETED', category='resolved_by_children', quality=quality)
        return combined

    def _restore_edges(self):
        stored = {t['task_id']: t for t in self.store.tasks()}
        pending = self.lake.con.execute('SELECT parent,child,ordinal FROM month_edges ORDER BY ordinal').fetchall()
        while pending:
            progress = False
            for edge in pending[:]:
                parent, child, _ = edge
                if parent not in self.tasks:
                    continue
                if child not in stored:
                    raise ValueError('拆批子任务丢失')
                task = stored[child]
                expected = capacity_task(task['method'], task['params'], self.plan['source'], revision='month-split:' + parent)
                if task['task_id'] != expected['task_id'] or task['expected'] != expected['expected']:
                    raise ValueError('拆批任务来源不符')
                self.tasks[child], self.roles[child] = expected, self.roles[parent]
                pending.remove(edge)
                progress = True
            if not progress:
                raise ValueError('拆批树存在循环或未知父任务')
        for parent, in self.lake.con.execute('SELECT DISTINCT parent FROM month_edges').fetchall():
            children = self._children(parent)
            child_codes = [s for c in children for s in self.tasks[c]['params']['symbol']]
            parent_task = self.tasks[parent]
            if (len(children) != 2 or len(child_codes) != len(set(child_codes)) or
                    set(child_codes) != set(parent_task['params']['symbol']) or
                    any(self.tasks[c]['method'] != parent_task['method'] or
                        self.tasks[c]['params'] | {'symbol': parent_task['params']['symbol']} != parent_task['params']
                        for c in children)):
                raise ValueError('拆批树不构成父请求的完整不交并集')

    def _adopt_cache(self):
        reference = next(r for r in self.plan['reuse'] if r['method'] == 'get_suspended_list')
        suspended, _ = read_reference(self.settings, reference)
        dates = pd.to_datetime(suspended.date.astype(str), format='mixed').dt.strftime('%Y%m%d')
        self.suspension = {(s,d): flag for s,d,flag in zip(suspended.symbol,dates,suspended.is_suspended)}
        for reference in self.plan['reuse']:
            frame, _ = read_reference(self.settings, reference)
            task = self.tasks[reference['task_id']]
            quality = self._quality(task, frame)
            if not quality['pass']:
                raise StopCapacity('cached_quality_changed')
            record = reference['record']
            self.lake.con.execute('INSERT INTO raw_batches VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                [record[k] for k in ('batch_id','request_key','method','fetched_at','manifest_path','manifest_sha256')])
            self.store.mark(task['task_id'], 'COMPLETED', batch=record['batch_id'], quality=quality)

    def run(self):
        with month_lock(self.settings,self.plan), Lake(month_settings(self.settings,self.plan)) as lake, ExitStack() as stack:
            self.lake, self.stack = lake, stack
            con = lake.con
            con.execute('CREATE TABLE IF NOT EXISTS month_plans(campaign VARCHAR PRIMARY KEY,plan_hash VARCHAR,plan_json VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS month_checks(check_id VARCHAR PRIMARY KEY,detail_json VARCHAR)')
            con.execute('CREATE TABLE IF NOT EXISTS month_edges(parent VARCHAR,child VARCHAR,ordinal INTEGER,PRIMARY KEY(parent,child))')
            con.execute('CREATE TABLE IF NOT EXISTS month_runtime(name VARCHAR PRIMARY KEY,value INTEGER)')
            row = con.execute('SELECT plan_hash FROM month_plans WHERE campaign=?', [self.campaign]).fetchone()
            if row and row[0] != self.plan['fingerprint']:
                raise ValueError('六月campaign计划已冻结，不能重置预算或变更来源')
            con.execute('INSERT INTO month_plans VALUES (?,?,?) ON CONFLICT DO NOTHING',
                        [self.campaign, self.plan['fingerprint'], json.dumps(self.plan, sort_keys=True)])
            con.execute("INSERT INTO month_runtime VALUES ('maximum_batch',?) ON CONFLICT DO NOTHING",[self.plan.get('batch_size',1000)])
            self.store = TaskStore(lake, campaign=self.campaign, budget=self.budget)
            self.store.register(self.plan['tasks'])
            self.store.recover()
            from .month_lifecycle import lifecycle_addendum
            addendum,self.lifecycle_reference=lifecycle_addendum(self.settings,self.plan,con,self.lifecycle_reference)
            self.lifecycle_facts=(addendum or {}).get('facts_used',[])
            self._restore_edges()
            self.started = self.store.used()
            stopped = None
            try:
                self._adopt_cache()
                for method in PRICE_METHODS:
                    for identifier in self.plan['price_roots'][method]:
                        self._resolve(identifier)
                for identifier in self.plan['validation_tasks']:
                    task = self.tasks[identifier]
                    control, passed = self._one(identifier)
                    if not passed:
                        raise StopCapacity('independent_validation_failed')
                    roots = self.plan.get('comparison_roots',self.plan['price_roots'])[task['method']]
                    prices = pd.concat([self._resolve(root) for root in roots], ignore_index=True)
                    subset = prices.loc[prices.symbol.isin(task['params']['symbol'])]
                    fields = PLAIN_FIELDS if task['method'] == PRICE_METHODS[0] else (['open','close'] if 'open' in task['params']['fields'] else ['close'])
                    result = compare_frames(subset, [control], fields)
                    self._check('independent:' + task['method'] + (':'+identifier if self.plan.get('post_fields') else ''), result)
                    if not result['pass']:
                        raise StopCapacity('independent_values_differ')
            except (StopCapacity, ProviderError) as exc:
                stopped = exc.category if isinstance(exc, ProviderError) else str(exc)
            summary = self.store.summary() | {'new_business_calls': self.store.used()-self.started,
                'stopped_reason': stopped, 'plan_fingerprint': self.plan['fingerprint'],
                'cache_batches_reused': [r['record']['batch_id'] for r in self.plan['reuse']],
                'edges': [list(r) for r in con.execute('SELECT parent,child,ordinal FROM month_edges ORDER BY parent,ordinal').fetchall()],
                'events': self.events, 'research_ready': False, 'completed_at': utc_now()}
        prefix='market_month_run_' if is_market_plan(self.plan) else 'june_month_run_'
        path = self.settings.reports / (prefix + uuid.uuid4().hex + '.json')
        json_new(path, summary)
        return summary | {'report_path': str(path)}


def run_month(settings, plan, pool, *, max_new_calls=0, **kwargs):
    return MonthSession(settings, pool, plan, max_new_calls=max_new_calls, **kwargs).run()
