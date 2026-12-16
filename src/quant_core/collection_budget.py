"""跨月调用统计与可选运行限额；历史预算留存，不作为长期授权门槛。"""
from contextlib import contextmanager
from contextvars import ContextVar
import json

from .provider import ProviderError
from .infra.artifacts import utc_now

_ACTIVE=ContextVar('quant_collection_budget',default=None)


def checked_call_limit(value):
    """None表示不设调用次数上限；0明确禁止新增请求。"""
    if value is not None and (type(value) is not int or value<0):
        raise ValueError('运行次数控制须为非负整数或None')
    return value


def calls_remaining(limit,used=0):
    checked_call_limit(limit)
    return None if limit is None else max(0,limit-used)


def call_limit_reached(limit,used):
    return limit is not None and used>=limit


def add_collection_arguments(parser):
    from .request_control import add_transport_arguments
    parser.add_argument('--max-new-calls',type=int,default=None,
        help='可选运行控制；省略不限制次数，0仅复用缓存，正整数限制本次运行')
    parser.add_argument('--authorize-new-requests',action='store_true',default=True,
        help='旧命令兼容，项目范围内采集已长期授权')
    add_transport_arguments(parser)


def bind_scope(con,campaign):
    active=_ACTIVE.get()
    if active is None:return
    guard,allowed=active
    if campaign not in allowed:raise ProviderError('outside_history_authorization')
    con.execute('CREATE TABLE IF NOT EXISTS collection_budget_binding(campaign VARCHAR PRIMARY KEY,scope_json VARCHAR)')
    saved=con.execute('SELECT scope_json FROM collection_budget_binding WHERE campaign=?',[campaign]).fetchone()
    identity={'history_id':guard.history_id,'catalog':guard.catalog}
    if saved and json.loads(saved[0])!=identity:raise ProviderError('global_budget_binding_conflict')
    con.execute('INSERT INTO collection_budget_binding VALUES (?,?) ON CONFLICT DO NOTHING',[campaign,json.dumps(identity,sort_keys=True)])


def bound_guard(con,campaign):
    exists=con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='collection_budget_binding'").fetchone()[0]
    saved=con.execute('SELECT scope_json FROM collection_budget_binding WHERE campaign=?',[campaign]).fetchone() if exists else None
    active=_ACTIVE.get()
    if saved:
        if active is None:raise ProviderError('global_budget_context_required')
        guard,allowed=active
        if campaign not in allowed or json.loads(saved[0])!={'history_id':guard.history_id,'catalog':guard.catalog}:
            raise ProviderError('global_budget_binding_conflict')
        return guard
    if active is not None:
        bind_scope(con,campaign)
        return active[0]
    return None


def preflight(con,campaign):
    guard=bound_guard(con,campaign)
    if guard:guard.check()


def release_for_transport():
    active = _ACTIVE.get()
    if active is not None and active[0].before_transport:
        active[0].before_transport()


class CollectionBudget:
    def __init__(self,con,*,history_id,catalog,total,max_new_calls,before_transport=None):
        self.before_transport = before_transport
        if type(total) is not int or total<1:raise ValueError('非法历史预算记录')
        checked_call_limit(max_new_calls)
        self.con,self.history_id,self.catalog,self.total=con,history_id,catalog,total
        self.limit,self.spent=max_new_calls,0
        con.execute('CREATE TABLE IF NOT EXISTS collection_budgets(history_id VARCHAR PRIMARY KEY,total BIGINT)')
        con.execute('CREATE TABLE IF NOT EXISTS collection_calls(history_id VARCHAR,campaign VARCHAR,task_id VARCHAR,attempt INTEGER,started_at VARCHAR,status VARCHAR,category VARCHAR,PRIMARY KEY(history_id,campaign,task_id,attempt))')
        con.execute('INSERT INTO collection_budgets VALUES (?,?) ON CONFLICT DO NOTHING',[history_id,total])
        if con.execute('SELECT total FROM collection_budgets WHERE history_id=?',[history_id]).fetchone()[0]!=total:
            raise ValueError('全局预算已冻结，不得因重启或换计划重置')

    def used(self):return self.con.execute('SELECT count(*) FROM collection_calls WHERE history_id=?',[self.history_id]).fetchone()[0]

    def check(self):
        if call_limit_reached(self.limit,self.spent):raise ProviderError('global_run_call_limit')

    def reserve(self,campaign,task_id,attempt):
        # 全局先落盘，月台账后提交，HTTP最后发送；跨库崩溃最多多占额度，绝不少计。
        key=[self.history_id,campaign,task_id,attempt]
        exists=self.con.execute('SELECT 1 FROM collection_calls WHERE history_id=? AND campaign=? AND task_id=? AND attempt=?',key).fetchone()
        if call_limit_reached(self.limit,self.spent):raise ProviderError('global_run_call_limit')
        if not exists:
            self.check()
            self.con.execute("INSERT INTO collection_calls VALUES (?,?,?,?,?,'RESERVED',NULL)",key+[utc_now()])
        self.spent+=1

    def finish(self,campaign,task_id,attempt,category):
        self.con.execute('UPDATE collection_calls SET status=?,category=? WHERE history_id=? AND campaign=? AND task_id=? AND attempt=?',
            ['ERROR' if category else 'RAW_SAVED',category,self.history_id,campaign,task_id,attempt])

    @contextmanager
    def activate(self,campaigns):
        if _ACTIVE.get() is not None:raise ValueError('全局预算上下文不能嵌套')
        token=_ACTIVE.set((self,set(campaigns)))
        try:yield self
        finally:_ACTIVE.reset(token)
