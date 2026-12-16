"""同一warehouse的串行网络节流及持久流量预留；不保存账号、头或响应内容。"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
import math
import tomllib
import uuid
from typing import ClassVar

from .infra.database import catalog_connection

from .config import PROJECT_ROOT
from .locking import exclusive_file_lock

CONTROL_CATEGORIES = ('client_daily_limit', 'client_rate_limit', 'client_cooldown', 'response_size_limit',
                      'history_billing_day_ended')
BILLING_TIMEZONE = timezone(timedelta(hours=8))
FUND_MODULE = 'market_funds'
MARKET_MODULES = ('stock_minute', 'stock_daily', FUND_MODULE)
MODULE_METER_VERSION = 'module-response-v1'


def quota_module(method):
    if method in ('get_stock_min', 'get_stock_min_pre', 'get_stock_min_post'):
        return 'stock_minute'
    if method in ('get_stock_daily', 'get_stock_daily_pre', 'get_stock_daily_post'):
        return 'stock_daily'
    if method in ('get_lhb_list', 'get_lhb_detail', 'get_margin', 'get_hsgt_hold', 'get_stock_flow'):
        return FUND_MODULE
    return 'other'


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
    max_rate: ClassVar[int] = 240
    max_budget: ClassVar[int] = 4_000_000_000
    requests_per_minute: int = 240
    daily_budget_bytes: int = 4_000_000_000
    external_reserve_bytes: int = 100_000_000
    response_cap_bytes: int = 64 * 1024 * 1024
    cooldown_seconds: int = 60
    billing_multiplier: float = 2.0
    per_request_overhead_bytes: int = 4096

    def __post_init__(self):
        limits = [(self.requests_per_minute, 1, self.max_rate), (self.daily_budget_bytes, 1, self.max_budget),
                  (self.external_reserve_bytes, 0, self.max_budget),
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


@dataclass(frozen=True)
class MarketModulePolicy(RequestPolicy):
    # The account's displayed 1.62 G reconciled to response bytes / 2**30.
    max_rate: ClassVar[int] = 300
    max_budget: ClassVar[int] = 5 * 1024**3
    requests_per_minute: int = 300
    daily_budget_bytes: int = 5 * 1024**3
    external_reserve_bytes: int = 0
    billing_multiplier: float = 1.0
    per_request_overhead_bytes: int = 0


METERED_REQUESTS = """SELECT a.*,coalesce(m.module,case when a.kind='authentication'
                      then 'other' else 'unclassified' end) as module
                      FROM network_attempts a LEFT JOIN network_modules m USING(attempt_id)"""


def load_request_policy(settings):
    with (PROJECT_ROOT / 'config/settings.example.toml').open('rb') as handle:
        defaults = tomllib.load(handle).get('request_control', {})
    with settings.config_path.open('rb') as handle:
        configured = tomllib.load(handle).get('request_control', {})
    return RequestPolicy(**(defaults | configured))


class RequestController:
    def __init__(self, settings, policy=None, *, clock=time.time, sleep=time.sleep, market_policy=None,
                 account_policy=None, admission_until=None):
        self.settings = settings
        self.policy = policy or load_request_policy(settings)
        self.market_policy = market_policy or MarketModulePolicy(response_cap_bytes=self.policy.response_cap_bytes,
                                                                 cooldown_seconds=self.policy.cooldown_seconds)
        self.account_policy = account_policy or MarketModulePolicy(response_cap_bytes=self.policy.response_cap_bytes)
        self.clock, self.sleep = clock, sleep
        self.admission_until = admission_until
        self.path = settings.state / 'api_control.duckdb'

    @contextmanager
    def _connection(self):
        # 多个采集任务共享同一请求/流量账本，仅等待短事务，避免已返回的回执因瞬时争用而丢失记账。
        with exclusive_file_lock(self.settings.state / 'api_control.lock',timeout=15.):
            with catalog_connection(self.path, read_only=False, timeout=15.) as con:
                con.execute('CREATE TABLE IF NOT EXISTS network_attempts(attempt_id VARCHAR PRIMARY KEY,started_at DOUBLE,day VARCHAR,kind VARCHAR,request_bytes BIGINT,response_bytes BIGINT,reserved_bytes BIGINT,finished BOOLEAN,category VARCHAR)')
                con.execute('CREATE INDEX IF NOT EXISTS network_time ON network_attempts(started_at)')
                con.execute('CREATE INDEX IF NOT EXISTS network_day ON network_attempts(day)')
                con.execute('CREATE TABLE IF NOT EXISTS network_state(name VARCHAR PRIMARY KEY,value DOUBLE)')
                con.execute('CREATE TABLE IF NOT EXISTS network_modules(attempt_id VARCHAR PRIMARY KEY,module VARCHAR NOT NULL)')
                yield con

    @staticmethod
    def _state(con, name):
        row = con.execute('SELECT value FROM network_state WHERE name=?', [name]).fetchone()
        return row[0] if row else 0.

    @staticmethod
    def _put(con, name, value):
        con.execute('INSERT INTO network_state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value', [name, value])

    def policy_for(self, module):
        if module in MARKET_MODULES:
            return self.market_policy
        if module == 'other':
            return self.policy
        raise ValueError('unrecognized quota module')

    def charge(self, module, requests, sent_bytes, response_bytes):
        body = response_bytes if module in MARKET_MODULES else sent_bytes + response_bytes
        return self.policy_for(module).estimated_bytes(body, requests)

    @staticmethod
    def _state_key(name, module):
        return name if module == 'other' else name + ':' + module

    def _fits_daily_budget(self, con, day, module, request_bytes):
        policy = self.policy_for(module)
        # Each HTTP transfer is counted once across all modules and authentication.
        used = con.execute("""SELECT coalesce(sum(CASE WHEN finished THEN response_bytes ELSE reserved_bytes END),0)
                              FROM network_attempts WHERE day=?""",[day]).fetchone()[0]
        # Only the interruptible minute history worker has an admission deadline.
        # Keep 512 MiB for the close, late corrections and independent retries.
        reserve = 512 * 1024**2 if self.admission_until is not None else 0
        if used + policy.response_cap_bytes + 1 + reserve > self.account_policy.daily_budget_bytes:
            return False
        received, sent, transfers = con.execute(f"""SELECT
            coalesce(sum(CASE WHEN finished THEN response_bytes ELSE reserved_bytes END),0),
            coalesce(sum(request_bytes),0),count(*) FROM ({METERED_REQUESTS})
            WHERE day=? AND module IN (?, 'unclassified')""", [day, module]).fetchone()
        charged = self.charge(module, transfers, sent, received)
        pending = self.charge(module, 1, request_bytes, policy.response_cap_bytes + 1)
        return charged + pending + policy.external_reserve_bytes <= policy.daily_budget_bytes

    def note_account_day_limit(self, at):
        """Use a real supplier daily rejection to stop all account routes until the next Beijing day."""
        local = datetime.fromtimestamp(at,BILLING_TIMEZONE)
        reset = (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        if reset <= self.clock():
            return
        with self._connection() as con:
            con.begin()
            self._put(con,'account_day_blocked_until',max(reset,self._state(con,'account_day_blocked_until')))
            # Already running clients from before the account guard also read these cooldown slots.
            for module in (*MARKET_MODULES,'other'):
                key=self._state_key('cooldown_until',module)
                self._put(con,key,max(reset,self._state(con,key)))
            con.commit()

    def market_request_fits_today(self, module):
        """A read of the same daily gate used by acquire; it does not allocate a request."""
        if module not in MARKET_MODULES:
            raise ValueError('not_a_response_metered_market_module')
        day = datetime.fromtimestamp(self.clock(), BILLING_TIMEZONE).date().isoformat()
        with self._connection() as con:
            return self.clock()>=self._state(con,'account_day_blocked_until') and self._fits_daily_budget(con, day, module, 0)

    def acquire(self, request_bytes, kind, module='other'):
        """调用前预留响应上限；崩溃保守占用，跨进程/重启不释放未完成预留。"""
        if type(request_bytes) is not int or request_bytes < 0 or kind not in ('authentication', 'business'):
            raise ValueError('非法网络计量')
        policy = self.policy_for(module)
        slot = self._state_key('next_slot', module)
        cooldown = self._state_key('cooldown_until', module)
        while True:
            with self._connection() as con:
                now = self.clock()
                if self.admission_until is not None and now >= self.admission_until:
                    raise RequestControlError('history_billing_day_ended')
                day = datetime.fromtimestamp(now, BILLING_TIMEZONE).date().isoformat()
                if now < self._state(con,'account_day_blocked_until'):
                    raise RequestControlError('client_daily_limit')
                if now < self._state(con, cooldown):
                    raise RequestControlError('client_cooldown')
                all_count=con.execute('SELECT count(*) FROM network_attempts WHERE started_at>?',[now-60.]).fetchone()[0]
                if all_count>=self.account_policy.requests_per_minute:
                    raise RequestControlError('client_rate_limit')
                count = con.execute(f"SELECT count(*) FROM ({METERED_REQUESTS}) WHERE started_at>? AND module IN (?, 'unclassified')", [now - 60., module]).fetchone()[0]
                if count >= policy.requests_per_minute:
                    raise RequestControlError('client_rate_limit')
                reserve = policy.response_cap_bytes + 1
                if not self._fits_daily_budget(con, day, module, request_bytes):
                    raise RequestControlError('client_daily_limit')
                wait = max(0., self._state(con, slot) - now)
                if wait <= 0:
                    identifier = uuid.uuid4().hex
                    con.execute('BEGIN')
                    try:
                        con.execute('INSERT INTO network_attempts VALUES (?,?,?,?,?,0,?,false,NULL)',
                                    [identifier, now, day, kind, request_bytes, reserve])
                        con.execute('INSERT INTO network_modules VALUES (?,?)', [identifier,module])
                        self._put(con, slot, now + 60. / policy.requests_per_minute)
                        con.execute('COMMIT')
                    except BaseException:
                        con.execute('ROLLBACK')
                        raise
                    return identifier
            self.sleep(min(wait, 1.))

    def next_retry_at(self,category,module='other'):
        """Return the ledger's Shanghai billing reset or next admissible rolling rate slot."""
        now = self.clock()
        policy = self.policy_for(module)
        if category in ('client_daily_limit','supplier_daily_limit'):
            minimum = policy.estimated_bytes(policy.response_cap_bytes+1)
            if minimum+policy.external_reserve_bytes>policy.daily_budget_bytes:
                raise ValueError('single_request_reservation_exceeds_daily_budget')
            local = datetime.fromtimestamp(now,BILLING_TIMEZONE)
            return (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        if category not in ('rate_limit','client_cooldown','client_rate_limit'):
            raise ValueError('no_quota_clock_for_this_failure')
        with self._connection() as con:
            cooldown = self._state(con,self._state_key('cooldown_until',module))
            count,oldest = con.execute(f"SELECT count(*),min(started_at) FROM ({METERED_REQUESTS}) WHERE started_at>? AND module IN (?, 'unclassified')",
                                       [now-60.,module]).fetchone()
            all_count,all_oldest = con.execute('SELECT count(*),min(started_at) FROM network_attempts WHERE started_at>?',
                                             [now-60.]).fetchone()
        rate_slot = oldest+60. if count>=policy.requests_per_minute else now
        if all_count>=self.account_policy.requests_per_minute:
            rate_slot=max(rate_slot,all_oldest+60.)
        if category=='rate_limit' and cooldown<=now:
            cooldown = now+policy.cooldown_seconds
        return max(now,cooldown,rate_slot)

    def finish(self, identifier, response_bytes, category=None, *, measured_terminal=False):
        if category=='supplier_daily_limit':
            self.note_account_day_limit(self.clock())
        with self._connection() as con:
            if category == 'interrupted' or (category == 'network_or_timeout' and not measured_terminal):
                con.execute('UPDATE network_attempts SET response_bytes=?,category=? WHERE attempt_id=? AND NOT finished',
                            [response_bytes,category,identifier])
                return
            con.execute('UPDATE network_attempts SET response_bytes=?,finished=true,category=? WHERE attempt_id=? AND NOT finished',
                        [response_bytes, category, identifier])
            if category == 'rate_limit':
                row = con.execute('SELECT module FROM network_modules WHERE attempt_id=?',[identifier]).fetchone()
                module = row[0] if row else 'other'
                key = self._state_key('cooldown_until',module)
                self._put(con, key, max(self._state(con,key), self.clock() + self.policy_for(module).cooldown_seconds))

    def summary(self):
        with self._connection() as con:
            rows = con.execute(f"""SELECT kind,count(*),sum(request_bytes),sum(response_bytes),
                sum(CASE WHEN finished THEN 0 ELSE reserved_bytes END),
                sum((CASE WHEN module IN ('stock_minute','stock_daily','market_funds') THEN 0 ELSE request_bytes END)
                  + (CASE WHEN finished THEN response_bytes ELSE reserved_bytes END))
                FROM ({METERED_REQUESTS}) GROUP BY kind""").fetchall()
            totals = con.execute(f"""SELECT module,count(*),sum(request_bytes),sum(case when finished then response_bytes else reserved_bytes end)
                                     FROM ({METERED_REQUESTS}) GROUP BY module""").fetchall()
            charges = {m: self.charge('other' if m == 'unclassified' else m, n, s, r) for m,n,s,r in totals}
            return {'transfers': [dict(zip(['kind','count','request_body_bytes','response_body_bytes','unfinished_reserved_bytes','charged_body_bytes'], row)) for row in rows],
                    'cooldown_until': self._state(con, 'cooldown_until'),
                    'policy':{'requests_per_minute':self.policy.requests_per_minute,'daily_budget_bytes':self.policy.daily_budget_bytes,
                        'billing_multiplier':self.policy.billing_multiplier,'per_request_overhead_bytes':self.policy.per_request_overhead_bytes,
                        'external_reserve_bytes':self.policy.external_reserve_bytes},
                    'account_policy':{'requests_per_minute':self.account_policy.requests_per_minute,
                                      'daily_budget_bytes':self.account_policy.daily_budget_bytes},
                    'estimated_bytes_by_module':charges, 'estimated_account_bytes':sum(charges.values()),
                    'scope': 'HTTP_body_bytes_not_TCP_headers_or_confirmed_supplier_billing'}
