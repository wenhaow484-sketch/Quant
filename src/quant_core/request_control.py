"""同一warehouse的串行网络节流及持久流量预留；不保存账号、头或响应内容。"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
import math
import tomllib
import uuid

import duckdb

from .config import PROJECT_ROOT
from .locking import exclusive_file_lock

CONTROL_CATEGORIES = ('client_daily_limit', 'client_rate_limit', 'client_cooldown', 'response_size_limit')
BILLING_TIMEZONE = timezone(timedelta(hours=8))


def add_transport_arguments(parser,*,legacy_flag='--allow-http-this-run',dest='allow_http_this_run'):
    group=parser.add_mutually_exclusive_group()
    group.add_argument(legacy_flag,dest=dest,action='store_true',default=True,
        help='旧命令兼容：项目已长期允许官方HTTP，无须逐次授权')
    group.add_argument('--https-only',dest=dest,action='store_false',help='仅使用HTTPS并严格验证证书，不回退HTTP')


class RequestControlError(RuntimeError):
    def __init__(self, category):
        self.category = category
        super().__init__('request_control:' + category)


@dataclass(frozen=True)
class RequestPolicy:
    requests_per_minute: int = 240
    daily_budget_bytes: int = 4_000_000_000
    external_reserve_bytes: int = 100_000_000
    response_cap_bytes: int = 64 * 1024 * 1024
    cooldown_seconds: int = 60
    billing_multiplier: float = 2.0
    per_request_overhead_bytes: int = 4096

    def __post_init__(self):
        limits = [(self.requests_per_minute, 1, 240), (self.daily_budget_bytes, 1, 4_000_000_000),
                  (self.external_reserve_bytes, 0, 4_000_000_000),
                  (self.per_request_overhead_bytes, 0, 1_000_000),
                  (self.response_cap_bytes, 1, 64 * 1024 * 1024), (self.cooldown_seconds, 60, 3600)]
        if any(type(value) is not int or not low <= value <= high for value, low, high in limits):
            raise ValueError('客户端请求控制参数超过安全边界')
        if self.daily_budget_bytes <= self.external_reserve_bytes:
            raise ValueError('每日预算必须大于其他会话预留')
        if (isinstance(self.billing_multiplier,bool) or not isinstance(self.billing_multiplier,(int,float)) or
            not math.isfinite(self.billing_multiplier) or self.billing_multiplier<1):
            raise ValueError('计费保守估算乘数至少为1且须有限')

    def estimated_bytes(self,body_bytes,requests=1):
        return math.ceil(body_bytes*self.billing_multiplier)+requests*self.per_request_overhead_bytes


def load_request_policy(settings):
    with (PROJECT_ROOT / 'config/settings.example.toml').open('rb') as handle:
        defaults = tomllib.load(handle).get('request_control', {})
    with settings.config_path.open('rb') as handle:
        configured = tomllib.load(handle).get('request_control', {})
    return RequestPolicy(**(defaults | configured))


class RequestController:
    def __init__(self, settings, policy=None, *, clock=time.time, sleep=time.sleep):
        self.settings = settings
        self.policy = policy or load_request_policy(settings)
        self.clock, self.sleep = clock, sleep
        self.path = settings.state / 'api_control.duckdb'

    @contextmanager
    def _connection(self):
        # 多个采集任务共享同一请求/流量账本，仅等待短事务，避免已返回的回执因瞬时争用而丢失记账。
        with exclusive_file_lock(self.settings.state / 'api_control.lock',timeout=15.):
            with duckdb.connect(str(self.path)) as con:
                con.execute('CREATE TABLE IF NOT EXISTS network_attempts(attempt_id VARCHAR PRIMARY KEY,started_at DOUBLE,day VARCHAR,kind VARCHAR,request_bytes BIGINT,response_bytes BIGINT,reserved_bytes BIGINT,finished BOOLEAN,category VARCHAR)')
                con.execute('CREATE INDEX IF NOT EXISTS network_time ON network_attempts(started_at)')
                con.execute('CREATE INDEX IF NOT EXISTS network_day ON network_attempts(day)')
                con.execute('CREATE TABLE IF NOT EXISTS network_state(name VARCHAR PRIMARY KEY,value DOUBLE)')
                yield con

    @staticmethod
    def _state(con, name):
        row = con.execute('SELECT value FROM network_state WHERE name=?', [name]).fetchone()
        return row[0] if row else 0.

    @staticmethod
    def _put(con, name, value):
        con.execute('INSERT INTO network_state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value', [name, value])

    def acquire(self, request_bytes, kind):
        """调用前预留响应上限；崩溃保守占用，跨进程/重启不释放未完成预留。"""
        if type(request_bytes) is not int or request_bytes < 0 or kind not in ('authentication', 'business'):
            raise ValueError('非法网络计量')
        while True:
            with self._connection() as con:
                now = self.clock()
                day = datetime.fromtimestamp(now, BILLING_TIMEZONE).date().isoformat()
                if now < self._state(con, 'cooldown_until'):
                    raise RequestControlError('client_cooldown')
                count = con.execute('SELECT count(*) FROM network_attempts WHERE started_at>?', [now - 60.]).fetchone()[0]
                if count >= self.policy.requests_per_minute:
                    raise RequestControlError('client_rate_limit')
                body,transfers = con.execute('SELECT coalesce(sum(request_bytes+CASE WHEN finished THEN response_bytes ELSE reserved_bytes END),0),count(*) FROM network_attempts WHERE day=?', [day]).fetchone()
                charged = self.policy.estimated_bytes(body,transfers)
                reserve = self.policy.response_cap_bytes + 1
                if charged + self.policy.estimated_bytes(request_bytes+reserve) + self.policy.external_reserve_bytes > self.policy.daily_budget_bytes:
                    raise RequestControlError('client_daily_limit')
                wait = max(0., self._state(con, 'next_slot') - now)
                if wait <= 0:
                    identifier = uuid.uuid4().hex
                    con.execute('BEGIN')
                    try:
                        con.execute('INSERT INTO network_attempts VALUES (?,?,?,?,?,0,?,false,NULL)',
                                    [identifier, now, day, kind, request_bytes, reserve])
                        self._put(con, 'next_slot', now + 60. / self.policy.requests_per_minute)
                        con.execute('COMMIT')
                    except BaseException:
                        con.execute('ROLLBACK')
                        raise
                    return identifier
            self.sleep(min(wait, 1.))

    def next_retry_at(self,category):
        """Return the ledger's Shanghai billing reset or next admissible rolling rate slot."""
        now = self.clock()
        if category=='client_daily_limit':
            minimum = self.policy.estimated_bytes(self.policy.response_cap_bytes+1)
            if minimum+self.policy.external_reserve_bytes>self.policy.daily_budget_bytes:
                raise ValueError('single_request_reservation_exceeds_daily_budget')
            local = datetime.fromtimestamp(now,BILLING_TIMEZONE)
            return (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        if category not in ('rate_limit','client_cooldown','client_rate_limit'):
            raise ValueError('no_quota_clock_for_this_failure')
        with self._connection() as con:
            cooldown = self._state(con,'cooldown_until')
            count,oldest = con.execute('SELECT count(*),min(started_at) FROM network_attempts WHERE started_at>?',
                                       [now-60.]).fetchone()
        rate_slot = oldest+60. if count>=self.policy.requests_per_minute else now
        if category=='rate_limit' and cooldown<=now:
            cooldown = now+self.policy.cooldown_seconds
        return max(now,cooldown,rate_slot)

    def finish(self, identifier, response_bytes, category=None):
        with self._connection() as con:
            if category in ('network_or_timeout','interrupted'):
                con.execute('UPDATE network_attempts SET response_bytes=?,category=? WHERE attempt_id=? AND NOT finished',
                            [response_bytes,category,identifier])
                return
            con.execute('UPDATE network_attempts SET response_bytes=?,finished=true,category=? WHERE attempt_id=? AND NOT finished',
                        [response_bytes, category, identifier])
            if category == 'rate_limit':
                self._put(con, 'cooldown_until', max(self._state(con, 'cooldown_until'), self.clock() + self.policy.cooldown_seconds))

    def summary(self):
        with self._connection() as con:
            rows = con.execute('SELECT kind,count(*),sum(request_bytes),sum(response_bytes),sum(CASE WHEN finished THEN 0 ELSE reserved_bytes END),sum(request_bytes+CASE WHEN finished THEN response_bytes ELSE reserved_bytes END) FROM network_attempts GROUP BY kind').fetchall()
            return {'transfers': [dict(zip(['kind','count','request_body_bytes','response_body_bytes','unfinished_reserved_bytes','charged_body_bytes'], row)) for row in rows],
                    'cooldown_until': self._state(con, 'cooldown_until'),
                    'policy':{'requests_per_minute':self.policy.requests_per_minute,'daily_budget_bytes':self.policy.daily_budget_bytes,
                        'billing_multiplier':self.policy.billing_multiplier,'per_request_overhead_bytes':self.policy.per_request_overhead_bytes,
                        'external_reserve_bytes':self.policy.external_reserve_bytes},
                    'estimated_account_bytes':self.policy.estimated_bytes(sum(r[5] or 0 for r in rows),sum(r[1] for r in rows)),
                    'scope': 'HTTP_body_bytes_not_TCP_headers_or_confirmed_supplier_billing'}
