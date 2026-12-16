"""受控研究参考采集：复用Raw/catalog与统一网络台账，不改旧候选快照。"""
from contextlib import ExitStack
from datetime import date
import inspect
import json
from pathlib import Path
import re
import time
import uuid

import pandas as pd

from .lake import Lake, PARAMS, request_key
from .infra.artifacts import json_new, utc_now
from .infra.hashing import sha256
from .provider import PandaDataProvider, ProviderError, _compact_date


REFERENCE_METHODS = frozenset({
    'get_index_detail', 'get_index_daily', 'get_index_indicator', 'get_industry_detail',
    'get_industry_constituents', 'get_stock_industry', 'get_share_float', 'get_fina_reports',
    'get_fina_forecast', 'get_fina_performance', 'get_factor', 'get_stock_cash_dividend',
    'get_stock_disclosure_date', 'get_margin', 'get_lhb_list', 'get_top_holders', 'get_block_trade',
    'get_stock_detail',
})


def validate_request(method, params):
    if method not in REFERENCE_METHODS:
        raise ValueError('非研究参考白名单接口')
    request_key(method, params)
    if method == 'get_stock_detail':
        fields = params.get('fields')
        names = [fields] if isinstance(fields, str) else fields
        allowed = {'symbol', 'name', 'listed_date', 'de_listed_date', 'sector_code_name', 'board_type'}
        if (not params.get('symbol') or not params.get('date') or not isinstance(names, list)
                or not names or any(not isinstance(f, str) or f not in allowed for f in names)):
            raise ValueError('财务研究分组只读取具名历史代码的日期化基础资料')
    for key, value in params.items():
        if key in ('start_date', 'end_date', 'date', 'info_date'):
            _compact_date(value)
        elif key in ('start_quarter', 'end_quarter'):
            if not isinstance(value, str) or not re.fullmatch(r'20\d{2}q[1-4]', value):
                raise ValueError('非法季度')
        elif key == 'is_latest':
            if type(value) is not bool:
                raise ValueError('is_latest须为布尔值')
        elif key in ('symbol', 'stock_symbol', 'fields', 'factors', 'industry_code'):
            values = [value] if isinstance(value, str) else value
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values) or len(set(values)) != len(values):
                raise ValueError('字段/代码必须为不重复字符串列表')
            if key in ('symbol', 'stock_symbol') and any(not re.fullmatch(r'\d{6}\.(SH|SZ)', v) for v in values):
                raise ValueError('仅沪深代码；指数仅研究参照')
        elif key in ('start_rank', 'end_rank', 'status'):
            if type(value) is not int:
                raise ValueError('整数参数类型错误')
        elif not isinstance(value, str):
            raise ValueError('字符串参数类型错误')
    if params.get('start_date', '') > params.get('end_date', '9999'):
        raise ValueError('日期范围倒置')
    if 'reference' in params and params['reference'] not in ('sws_2021', 'sws_2014'):
        raise ValueError('尚未审核的行业分类标准')
    if params.get('type', 'stock') != 'stock' and method == 'get_factor':
        raise ValueError('仅股票因子')
    if params.get('market', 'cn') != 'cn':
        raise ValueError('仅中国市场')
    if method == 'get_fina_performance' and 'info_date' in params and 'end_quarter' in params:
        raise ValueError('SDK会忽略季度；快报查询须明确选择info_date或end_quarter')
    return request_key(method, params)


class ReferenceProvider(PandaDataProvider):
    def __init__(self, settings, tasks, *, allow_http=True):
        super().__init__(settings, allow_http=allow_http, timeout=35)
        self.max_calls = None
        self.approved = {validate_request(t['method'], t['params']) for t in tasks}

    def _failure(self, exc):
        # 仅记录异常类名，不记录可能包含认证/响应正文的异常文本。
        self.meta['last_failure_type'] = type(exc).__name__
        return super()._failure(exc)

    def _params(self, method, params):
        if validate_request(method, params) not in self.approved:
            raise ProviderError('outside_reference_plan')
        # Some SDK methods append default fields in place. The approved request and its Raw
        # manifest must retain the exact input even when later batches share a projection.
        out = {k: v.copy() if isinstance(v, list) else v for k, v in params.items()}
        for key in ('start_date', 'end_date', 'date', 'info_date'):
            if key in out:
                out[key] = _compact_date(out[key])
        return out

    def __enter__(self):
        super().__enter__()
        try:
            methods = sorted(REFERENCE_METHODS)
            self.meta['reference_sdk_contracts'] = {}
            for method in methods:
                fn = getattr(self._sdk, method)
                path = Path(inspect.getsourcefile(fn))
                self.meta['reference_sdk_contracts'][method] = {
                    'signature': str(inspect.signature(fn)), 'source_file': path.name,
                    'sha256': sha256(path)}
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise


def audit_tasks():
    tasks = []
    def add(name, method, **params):
        tasks.append(dict(id=name, method=method, params=params))
    add('index_catalog', 'get_index_detail', fields=[])
    sample = ['000001.SZ', '600519.SH', '300750.SZ', '600256.SH', '002411.SZ', '600811.SH']
    for day in ('2021-01-04', '2021-12-13', '2025-10-31'):
        add('industry_' + day, 'get_industry_constituents', stock_symbol=sample,
            reference='sws_2021', date=day, fields=[])
    add('industry_definitions', 'get_industry_detail', reference='sws_2021', level='L1', fields=[])
    add('industry_current', 'get_stock_industry', stock_symbol=sample, reference='sws_2021', level='L1')
    for start, end in (('2021-01-01', '2021-03-31'), ('2023-06-01', '2023-07-31'), ('2025-05-01', '2025-06-30')):
        add('shares_' + start, 'get_share_float', symbol=sample, start_date=start, end_date=end, fields=[])
    financial = ['000001.SZ', '600519.SH', '601318.SH', '002411.SZ']
    for latest in (False, True):
        add('financial_versions_' + str(latest), 'get_fina_reports', symbol=financial,
            start_quarter='2023q1', end_quarter='2024q4', date='2025-05-01', is_latest=latest, fields=[])
    add('financial_before_disclosure', 'get_fina_reports', symbol=financial,
        start_quarter='2023q4', end_quarter='2023q4', date='2024-01-01', is_latest=False, fields=[])
    for method in ('get_fina_forecast', 'get_fina_performance'):
        add(method, method, symbol=financial, end_quarter='2023q4', fields=[])
    # 首次调查的空因子列表已被SDK拒绝；复用后续已核验的明确字段请求。
    add('factor_fields_verified', 'get_factor', symbol=['000001.SZ','300750.SZ','600519.SH','600256.SH'],
        start_date='2023-06-01', end_date='2023-06-30', type='stock', factors=['market_cap','turnover'])
    for method in ('get_stock_cash_dividend', 'get_stock_disclosure_date', 'get_margin', 'get_lhb_list', 'get_top_holders', 'get_block_trade'):
        add(method, method, symbol=sample, start_date='2023-01-01', end_date='2023-12-31', fields=[])
    return tasks


def collect(settings, tasks, *, allow_http=True, provider=None, max_attempts=2, progress=print,
            peak_memory=lambda:None, refresh_tasks=()):
    """先落盘请求方案；完整Raw按哈希复用。错误留痕、有限重试；无Core成功标记。"""
    if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
        raise ValueError('重试上限须在1至3')
    identifiers = [t['id'] for t in tasks]
    if len(set(identifiers)) != len(tasks):
        raise ValueError('任务名称重复')
    refresh_tasks = set(refresh_tasks)
    if not refresh_tasks.issubset(identifiers):
        raise ValueError('刷新请求超出本次采集方案')
    for task in tasks:
        if set(task) != {'id', 'method', 'params'}:
            raise ValueError('未知任务字段')
        validate_request(task['method'], task['params'])
    run = settings.reports/'research_reference_v1'/('run-' + uuid.uuid4().hex)
    run.mkdir(parents=True, exist_ok=False)
    json_new(run/'request_plan.json', dict(schema_version=1, tasks=tasks, created_at=utc_now()))
    started = time.monotonic()
    results, attempts, metrics = [], [], []
    consecutive_errors = 0
    with Lake(settings) as lake, lake.writer(), ExitStack() as stack:
        active = None
        for i, task in enumerate(tasks):
            method, params = task['method'], task['params']
            record = None if task['id'] in refresh_tasks else lake.cached(method, params)
            reused = record is not None
            if not reused and consecutive_errors >= 3:
                item = dict(task=task, status='ERROR', category='not_attempted_after_consecutive_errors')
                results.append(item)
                json_new(run/f'task-{i:04d}.json', item)
                continue
            error = None
            for attempt in range(1, max_attempts + 1):
                try:
                    if record is None:
                        if active is None:
                            active = stack.enter_context(provider if provider is not None else
                                ReferenceProvider(settings, tasks, allow_http=allow_http))
                        frame = active.fetch(method, params)
                        record = lake.save_raw(method, params, frame, active.meta, active.sensitive_values)
                        attempts.append(dict(task=task['id'], attempt=attempt, status='RAW_SAVED'))
                    frame, meta = lake.read_raw(record)
                    error = None
                    break
                except ProviderError as exc:
                    error = exc.category
                    attempts.append(dict(task=task['id'], attempt=attempt, status='ERROR', category=error))
                    json_new(run/f'error-{i}-{attempt}.json', attempts[-1])
                    if error not in ('network_or_timeout', 'rate_limit', 'client_cooldown', 'client_rate_limit') or active is None:
                        break
                    if attempt < max_attempts:
                        # 控制器已记录冷却；此调用发生在独立CLI进程，主会话继续汇报。
                        time.sleep(61 if 'limit' in error or 'cooldown' in error else 2)
            item = dict(task=task, status='ERROR', category=error) if error else dict(
                task=task, status='EMPTY' if frame.empty else 'OK', rows=len(frame),
                columns=list(frame.columns), record=record, reused=reused,
                fetched_at=meta['fetched_at'])
            results.append(item)
            if error:
                consecutive_errors += 1
                if error in ('authentication', 'authentication_not_established', 'client_daily_limit'):
                    consecutive_errors = 3
            elif not reused:
                consecutive_errors = 0
            json_new(run/f'task-{i:04d}.json', item)
            progress(f"{i+1}/{len(tasks)} {task['id']} {item['status']} rows={item.get('rows', 0)} reused={reused}")
        if active is not None:
            metrics = active.transfer_metrics()
    report = dict(schema_version=1, kind='research_reference_collection_v1', status='recorded',
        research_ready=False, results=results, attempts=attempts, network_transfers=metrics,
        elapsed_seconds=time.monotonic()-started, completed_at=utc_now(),
        peak_working_set_bytes=peak_memory(),
        plan_sha256=sha256(run/'request_plan.json'))
    json_new(run/'collection.json', report)
    return run/'collection.json'
