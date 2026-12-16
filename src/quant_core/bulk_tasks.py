"""月度任务与持久预算；只实现本轮有限执行器，不开放全市场下载。"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json

import pandas as pd

from .config import within_root
from .lake import request_key, utc_now
from .provider import ProviderError
from .locking import exclusive_file_lock

PILOT_SYMBOLS = ['000001.SZ', '002411.SZ', '600000.SH', '600519.SH', '000858.SZ', '000002.SZ', '600518.SH']
CAMPAIGN = 'pilot_202306_v1'
MAX_TASK_ATTEMPTS = 2


def bulk_settings(settings):
    return replace(settings, catalog=within_root(settings.warehouse, 'state/bulk_stage1.duckdb'))


def task_spec(method, params, *, expected_keys=None, expected_dates=None, priority=20, revision='base', expected_context=None):
    key = request_key(method, params)
    expected = {'keys': expected_keys or [], 'dates': expected_dates or []}
    if expected_context is not None:
        expected['context'] = expected_context
    identity = {'request_key': key, 'expected': expected, 'revision': revision}
    task_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return {'task_id': task_id, 'method': method, 'params': params, 'expected': expected,
            'priority': priority, 'revision': revision}


def calendar_keys(symbols, dates, *, delistings=None):
    delistings = delistings or {}
    return [[s, pd.Timestamp(d).strftime('%Y%m%d')] for s in symbols for d in dates
            if s not in delistings or pd.Timestamp(d) < pd.Timestamp(delistings[s])]


POST_OPEN_FIELDS=['symbol','date','open','close']
# open+close组合已独立拆分验证1000只月批；仍受2万证券日包络限制。
POST_OPEN_VERIFIED_BATCH=1000


def monthly_quote_tasks(universe, dates, *, batch_size, start, end, method='get_stock_daily', batch_policy=None, expected_context=None,post_open=False):
    """仅从历史逐日并集生成范围；此函数生成计划不代表获准执行。"""
    if post_open and method=='get_stock_daily_post':batch_size=min(batch_size,POST_OPEN_VERIFIED_BATCH)
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError('批量大小必须先验证')
    if method not in ('get_stock_daily', 'get_stock_daily_post') or pd.Timestamp(start) > pd.Timestamp(end):
        raise ValueError('行情接口或起止日期不合法')
    from .research_dataset import is_shsz_ashare
    if universe.duplicated(['stock_code', 'trade_date']).any() or not universe.stock_code.map(is_shsz_ashare).all():
        raise ValueError('历史股票池业务键或证券范围不合法')
    if dates is not None and not universe.trade_date.isin(pd.DatetimeIndex(dates)).all():
        raise ValueError('历史股票池存在交易日历外日期')
    if batch_policy is not None:
        from .research_dataset import _calendar
        if dates is None:
            raise ValueError('自适应月批次需要显式已核验交易日历')
        dates = _calendar(dates)
    tasks = []
    for month in pd.period_range(start, end, freq='M'):
        left, right = max(pd.Timestamp(start), month.start_time), min(pd.Timestamp(end), month.end_time.normalize())
        part = universe.loc[universe.trade_date.between(left, right)]
        codes = sorted(set(part.stock_code))
        actual_size = batch_size
        if codes and batch_policy is not None:
            sessions = int(((dates>=left)&(dates<=right)).sum())
            actual_size = min(batch_size,batch_policy.size_for_sessions(sessions))
        for offset in range(0, len(codes), actual_size):
            symbols = codes[offset:offset + actual_size]
            keys = [] if expected_context is not None else [[r.stock_code, r.trade_date.strftime('%Y%m%d')] for r in
                    part.loc[part.stock_code.isin(symbols)].itertuples()]
            params = {'symbol': symbols, 'start_date': left.strftime('%Y%m%d'), 'end_date': right.strftime('%Y%m%d'),
                      'fields': [] if method == 'get_stock_daily' else (list(POST_OPEN_FIELDS) if post_open else ['symbol', 'date', 'close']), 'indicator': '', 'st': True}
            tasks.append(task_spec(method, params, expected_keys=keys, expected_context=expected_context))
    return tasks


def pilot_plan(calendar):
    june = [pd.Timestamp(d).strftime('%Y%m%d') for d in calendar if pd.Timestamp('2023-06-01') <= d <= pd.Timestamp('2023-06-30')]
    if '20230619' not in june or len(june) != 20:
        raise ValueError('试点日历不符合已核验的2023年6月范围')
    tasks = [task_spec('get_trade_list', {'date': ['20230601', '20230619'], 'exchange': 'SH'},
                       expected_dates=['20230601', '20230619'], priority=0)]
    remaining = [d for d in june if d not in ('20230601', '20230619')]
    for i in range(0, len(remaining), 3):
        days = remaining[i:i+3]
        tasks.append(task_spec('get_trade_list', {'date': days, 'exchange': 'SH'}, expected_dates=days, priority=1))
    tasks.append(task_spec('get_suspended_list', {'start_date': '20230601', 'end_date': '20230630', 'is_suspended': True}, priority=2))
    tasks.append(task_spec('get_suspended_list', {'start_date': '20230601', 'end_date': '20230601', 'is_suspended': True}, priority=3))
    for method in ('get_suspended_list', 'get_st_list'):
        span = [d for d in calendar if pd.Timestamp('2023-05-01') <= d <= pd.Timestamp('2023-07-31')]
        tasks.append(task_spec(method, {'symbol': PILOT_SYMBOLS, 'start_date': '20230501', 'end_date': '20230731'},
            expected_keys=calendar_keys(PILOT_SYMBOLS, span, delistings={'002411.SZ': '2023-07-12'}), priority=4))
    for month in pd.period_range('2023-05', '2023-07', freq='M'):
        span = [d for d in calendar if month.start_time <= d <= month.end_time]
        for method in ('get_stock_daily', 'get_stock_daily_post'):
            params = {'symbol': PILOT_SYMBOLS, 'start_date': month.start_time.strftime('%Y%m%d'),
                      'end_date': month.end_time.strftime('%Y%m%d'), 'fields': [] if method == 'get_stock_daily' else ['symbol','date','close'],
                      'indicator': '', 'st': True}
            tasks.append(task_spec(method, params, expected_keys=calendar_keys(PILOT_SYMBOLS, span, delistings={'002411.SZ': '2023-07-12'}), priority=10))
    tasks.append(task_spec('get_stock_daily', {'symbol': PILOT_SYMBOLS[:2], 'start_date': '20230601', 'end_date': '20230630',
        'fields': [], 'indicator': '', 'st': True}, expected_keys=calendar_keys(PILOT_SYMBOLS[:2], [pd.Timestamp(d) for d in june]), priority=5))
    return tasks


@contextmanager
def runner_lock(settings):
    """OS文件锁在崩溃后自动释放；不删除其他进程的锁文件。"""
    with exclusive_file_lock(settings.state / 'bulk_stage1.runner.lock'):
        yield


class TaskStore:
    @property
    def con(self):
        return self.lake.con if hasattr(self, "lake") else self._reader

    @con.setter
    def con(self, value):
        # Compatibility with existing read-only catalog reports.
        self._reader = value

    def __init__(self, lake, campaign=CAMPAIGN, budget=30):
        self.lake, self.campaign = lake, campaign
        # 冻结预算保留作历史计划记录；实际请求由统一流量/速率及有限重试控制。
        if type(budget) is not int or not 1 <= budget <= 1_000_000:
            raise ValueError('campaign预算必须为正整数且不超过管理计数边界')
        self.con.execute('CREATE TABLE IF NOT EXISTS campaigns(campaign VARCHAR PRIMARY KEY,budget INTEGER)')
        self.con.execute('CREATE TABLE IF NOT EXISTS download_tasks(campaign VARCHAR,task_id VARCHAR,method VARCHAR,params_json VARCHAR,expected_json VARCHAR,revision VARCHAR,priority INTEGER,status VARCHAR,attempts INTEGER,raw_batch_id VARCHAR,category VARCHAR,retry_at VARCHAR,quality_json VARCHAR,PRIMARY KEY(campaign,task_id))')
        self.con.execute('CREATE TABLE IF NOT EXISTS api_attempts(campaign VARCHAR,task_id VARCHAR,attempt INTEGER,started_at VARCHAR,finished_at VARCHAR,elapsed_seconds DOUBLE,status VARCHAR,category VARCHAR,rows INTEGER)')
        self.con.execute('INSERT INTO campaigns VALUES (?,?) ON CONFLICT DO NOTHING', [campaign,budget])
        stored = self.con.execute('SELECT budget FROM campaigns WHERE campaign=?',[campaign]).fetchone()[0]
        if stored != budget:
            raise ValueError('不允许静默变更已存在预算')
        from .collection_budget import bind_scope
        bind_scope(self.con,self.campaign)

    def register(self, tasks):
        for task in tasks:
            self.con.execute("INSERT INTO download_tasks VALUES (?,?,?,?,?,?,?,'PENDING',0,NULL,NULL,NULL,NULL) ON CONFLICT DO NOTHING",
                [self.campaign,task['task_id'],task['method'],json.dumps(task['params'],sort_keys=True),json.dumps(task['expected'],sort_keys=True),task['revision'],task['priority']])

    def used(self):
        return self.con.execute('SELECT count(*) FROM api_attempts WHERE campaign=?',[self.campaign]).fetchone()[0]

    def budget(self):
        return self.con.execute('SELECT budget FROM campaigns WHERE campaign=?',[self.campaign]).fetchone()[0]

    def recover(self):
        # 只能在取得独占OS锁后调用；RUNNING不等于远程请求一定未完成。
        self.con.execute("UPDATE download_tasks SET status='RETRY',category='interrupted',retry_at=NULL WHERE campaign=? AND status='RUNNING'",[self.campaign])
        self.con.execute("UPDATE api_attempts SET status='INTERRUPTED',category='interrupted' WHERE campaign=? AND status='STARTED'",[self.campaign])

    def tasks(self):
        names = ['task_id','method','params','expected','revision','priority','status','attempts','raw_batch_id','category','retry_at','quality']
        rows = self.con.execute('SELECT task_id,method,params_json,expected_json,revision,priority,status,attempts,raw_batch_id,category,retry_at,quality_json FROM download_tasks WHERE campaign=? ORDER BY priority,task_id',[self.campaign]).fetchall()
        result = []
        for row in rows:
            task = dict(zip(names,row))
            for name in ('params','expected','quality'):
                task[name] = json.loads(task[name]) if task[name] else None
            result.append(task)
        return result

    def mark(self, task_id, status, *, category=None, batch=None, quality=None, retry_at=None):
        if status not in ('PENDING','RUNNING','COMPLETED','FAILED','RETRY'):
            raise ValueError('非法任务状态')
        self.con.execute('UPDATE download_tasks SET status=?,category=?,raw_batch_id=coalesce(?,raw_batch_id),quality_json=coalesce(?,quality_json),retry_at=? WHERE campaign=? AND task_id=?',
                         [status,category,batch,json.dumps(quality) if quality is not None else None,retry_at,self.campaign,task_id])

    def reserve(self, task_id):
        self.con.execute('BEGIN TRANSACTION')
        try:
            number = self.con.execute('SELECT attempts FROM download_tasks WHERE campaign=? AND task_id=?',[self.campaign,task_id]).fetchone()[0] + 1
            if number > MAX_TASK_ATTEMPTS:
                raise ProviderError('task_attempt_limit')
            from .collection_budget import bound_guard
            guard=bound_guard(self.con,self.campaign)
            if guard:guard.reserve(self.campaign,task_id,number)
            self.con.execute("UPDATE download_tasks SET attempts=?,status='RUNNING' WHERE campaign=? AND task_id=?",[number,self.campaign,task_id])
            self.con.execute("INSERT INTO api_attempts VALUES (?,?,?,?,NULL,NULL,'STARTED',NULL,NULL)",[self.campaign,task_id,number,utc_now()])
            self.con.execute('COMMIT')
            return number
        except BaseException:
            self.con.execute('ROLLBACK')
            raise

    def finish_attempt(self, task_id, number, elapsed, category=None, rows=None):
        self.con.execute('UPDATE api_attempts SET finished_at=?,elapsed_seconds=?,status=?,category=?,rows=? WHERE campaign=? AND task_id=? AND attempt=?',
                         [utc_now(),elapsed,'ERROR' if category else 'SAVED',category,rows,self.campaign,task_id,number])
        from .collection_budget import bound_guard
        guard=bound_guard(self.con,self.campaign)
        if guard:guard.finish(self.campaign,task_id,number,category)

    def summary(self):
        return {'campaign':self.campaign,'budget':self.budget(),'budget_enforced':False,'used_business_calls':self.used(),
                'states':dict(self.con.execute('SELECT status,count(*) FROM download_tasks WHERE campaign=? GROUP BY status',[self.campaign]).fetchall())}
