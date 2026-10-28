"""2023年6月有界容量试验计划；独立30次预算，不提供全市场月行情执行。"""
from dataclasses import dataclass, replace
import hashlib
import json
import tomllib

import duckdb
import pandas as pd

from .bulk_tasks import PILOT_SYMBOLS, bulk_settings, task_spec
from .bulk_storage import query_bulk_pilot
from .config import PROJECT_ROOT, within_root
from .interface_probe import PandaDataProbeProvider
from .lake import request_key
from .provider import ProviderError
from .research_dataset import is_shsz_ashare

CAPACITY_CAMPAIGN = 'capacity_202306_v1'
CAPACITY_BUDGET = 30
CAPACITY_SIZES = (100, 200, 500, 1000)
PRICE_METHODS = ('get_stock_daily', 'get_stock_daily_post')
PLAIN_FIELDS = ['open','high','low','close','pre_close','volume','amount','trade_status','limit_up','limit_down']


def capacity_settings(settings):
    return replace(settings, catalog=within_root(settings.warehouse, 'state/bulk_capacity_202306_v1.duckdb'))


@dataclass(frozen=True)
class AdaptiveBatchPolicy:
    initial_size: int = 1000
    minimum_size: int = 25
    maximum_size: int = 1000
    maximum_security_days: int = 20_000
    target_seconds: float = 10.
    target_response_bytes: int = 8 * 1024 * 1024

    def __post_init__(self):
        if any(type(v) is not int for v in (self.initial_size, self.minimum_size, self.maximum_size, self.maximum_security_days, self.target_response_bytes)):
            raise ValueError('批次参数必须为整数')
        if not 1 <= self.minimum_size <= self.initial_size <= self.maximum_size <= 1000 or not 1<=self.maximum_security_days<=20_000 or self.target_response_bytes <= 0 or not 0 < self.target_seconds <= 60:
            raise ValueError('批次参数超出本轮容量验证边界')

    def size_for_sessions(self, sessions):
        if type(sessions) is not int or not 1<=sessions<=31:
            raise ValueError('月度交易日数异常')
        size = min(self.initial_size,self.maximum_size,self.maximum_security_days//sessions)
        if size<1:
            raise ValueError('已验证证券日范围不足')
        return size

    def next_size(self, current, seconds, response_bytes, *, complete=True, allow_growth=False, sessions=20):
        if not complete:
            return max(self.minimum_size, current // 2)
        bound = min(self.maximum_size, int(current * self.target_seconds / max(seconds, .001)),
                    int(current * self.target_response_bytes / max(response_bytes, 1)))
        ceiling = min(self.size_for_sessions(sessions), current * 2) if allow_growth else min(current,self.size_for_sessions(sessions))
        return min(ceiling,max(self.minimum_size,min(bound,ceiling)))

    def split(self, symbols):
        if len(symbols) <= self.minimum_size:
            return []
        midpoint = len(symbols) // 2
        return [symbols[:midpoint], symbols[midpoint:]]


def load_batch_policy(settings):
    with (PROJECT_ROOT/'config/settings.example.toml').open('rb') as handle:
        defaults = tomllib.load(handle).get('bulk_download',{})
    with settings.config_path.open('rb') as handle:
        local = tomllib.load(handle).get('bulk_download',{})
    return AdaptiveBatchPolicy(**(defaults | local))


def load_capacity_pool(settings):
    with duckdb.connect(str(bulk_settings(settings).catalog), read_only=True) as con:
        row = con.execute("SELECT publication_id,core_manifest,core_sha256 FROM bulk_publications JOIN current_bulk USING(publication_id) WHERE tag='pilot'").fetchone()
    if not row:
        raise ValueError('容量测试需要既有已发布六月历史候选池')
    pool = query_bulk_pilot(settings, 'SELECT stock_code,trade_date,in_trade_list,in_suspended_list,identity_warning FROM pilot_core.universe')
    pool['trade_date'] = pd.to_datetime(pool.trade_date)
    if pool.duplicated(['stock_code','trade_date']).any() or set(pool.trade_date.dt.strftime('%Y%m')) != {'202306'} or pool.trade_date.nunique() != 20:
        raise ValueError('历史候选池范围或业务键不符')
    if not pool.stock_code.map(is_shsz_ashare).all():
        raise ValueError('历史候选池包含研究范围外证券')
    return pool, {'publication_id': row[0], 'core_manifest': row[1], 'core_sha256': row[2],
                  'expected_rule': 'historical_union_security_days_v1'}


def representative_symbols(pool, count=1000):
    blocked = set(pool.loc[pool.identity_warning, 'stock_code'])
    allowed = set(pool.stock_code) - blocked
    if not set(PILOT_SYMBOLS).issubset(allowed):
        raise ValueError('代表性样本缺少既有普通/ST/停牌/后来退市锚点')
    flags = pool.groupby('stock_code').agg(traded=('in_trade_list','any'), suspended=('in_suspended_list','sum'))
    permanent = sorted(set(flags.index[~flags.traded & flags.suspended.eq(20)]) & allowed)
    anchors = list(dict.fromkeys(PILOT_SYMBOLS + permanent))
    others = sorted(allowed - set(anchors), key=lambda code: hashlib.sha256(('capacity-202306-v1:' + code).encode()).hexdigest())
    chosen = (anchors + others)[:count]
    if len(chosen) != count:
        raise ValueError('历史池不足以生成指定容量样本')
    return chosen


def capacity_task(method, params, source, *, revision='base'):
    return task_spec(method, params, expected_context=source, revision=revision)


def quote_task(method, symbols, source, *, revision='base'):
    return capacity_task(method, {'symbol': list(symbols), 'start_date':'20230601','end_date':'20230630',
        'fields': [] if method == 'get_stock_daily' else ['symbol','date','close'], 'indicator':'','st':True},
        source, revision=revision)


def capacity_plan(pool, source, *, sizes=CAPACITY_SIZES):
    sizes = tuple(sizes)
    if not sizes or sizes != tuple(n for n in CAPACITY_SIZES if n <= max(sizes)):
        raise ValueError('容量档位必须从100开始按已声明档位递增')
    symbols = representative_symbols(pool)
    tasks, stages = {}, []
    for size, part_size in zip(CAPACITY_SIZES, (50, 100, 200, 500)):
        if size not in sizes:
            continue
        checks = []
        for method in PRICE_METHODS:
            whole = quote_task(method, symbols[:size], source)
            parts = [quote_task(method, symbols[i:min(i+part_size,size)], source) for i in range(0,size,part_size)]
            for task in [whole] + parts:
                tasks[task['task_id']] = task
            checks.append({'method':method, 'whole':whole['task_id'], 'parts':[t['task_id'] for t in parts]})
        stages.append({'size':size,'checks':checks})
    repeats = []
    for method in PRICE_METHODS:
        task = quote_task(method, symbols[:max(sizes)], source, revision='stability-repeat-1')
        tasks[task['task_id']] = task
        repeats.append({'method':method,'task_id':task['task_id']})
    market = []
    params = {'start_date':'20230619','end_date':'20230619','fields':[],'indicator':'','st':True}
    task = capacity_task('get_stock_daily', params, source)
    tasks[task['task_id']] = task
    market.append({'role':'one_market_day','task_id':task['task_id']})
    for method, field in [('get_suspended_list','is_suspended'),('get_st_list','is_st')]:
        for role, extra in [('market_true',{field:True}),('market_unfiltered',{}),('sample_unfiltered',{'symbol':symbols[:max(sizes)]})]:
            task = capacity_task(method, {'start_date':'20230601','end_date':'20230630'} | extra, source)
            tasks[task['task_id']] = task
            market.append({'role':role,'method':method,'task_id':task['task_id']})
    identity = {'campaign':CAPACITY_CAMPAIGN,'source':source,'symbols':symbols,'sizes':list(sizes),
                'tasks':list(tasks.values()),'stages':stages,'repeats':repeats,'market':market,'budget':30}
    fingerprint = hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
    return identity | {'fingerprint':fingerprint,'full_month_price_execution_authorized':False,'research_ready':False}


def expected_for(task, pool):
    params, method = task['params'], task['method']
    selected = pool.loc[pool.trade_date.between(pd.Timestamp(params['start_date']), pd.Timestamp(params['end_date']))]
    if params.get('symbol'):
        selected = selected.loc[selected.stock_code.isin(params['symbol'])]
    filtered = ((method == 'get_suspended_list' and params.get('is_suspended') is not None) or
                (method == 'get_st_list' and params.get('is_st') is not None))
    return {'keys': [] if filtered else [[r.stock_code,r.trade_date.strftime('%Y%m%d')] for r in selected.itertuples()],
            'dates': []}


def validate_capacity_scope(method, params, symbols):
    request_key(method, params)
    if method not in (*PRICE_METHODS,'get_suspended_list','get_st_list'):
        raise ProviderError('outside_capacity_scope')
    start, end = params.get('start_date'), params.get('end_date')
    requested = params.get('symbol')
    if requested is not None and (not isinstance(requested,list) or not requested or len(requested)>1000 or
                                 len(set(requested))!=len(requested) or not set(requested).issubset(symbols)):
        raise ProviderError('outside_capacity_scope')
    if method in PRICE_METHODS:
        if params.get('indicator')!='' or params.get('st') is not True:
            raise ProviderError('filtered_sample_not_allowed')
        if not requested:
            if method!='get_stock_daily' or start!=end or start!='20230619':
                raise ProviderError('outside_capacity_scope')
        elif (start,end)!=('20230601','20230630'):
            raise ProviderError('outside_capacity_scope')
    elif (start,end)!=('20230601','20230630'):
        raise ProviderError('outside_capacity_scope')


class CapacityProvider(PandaDataProbeProvider):
    def __init__(self, settings, plan, *, allow_http=False, remaining=30):
        super().__init__(settings, allow_http=allow_http)
        self.max_calls = max(1,min(30,remaining))
        self.timeout = 45
        self.symbols = set(plan['symbols'])
        self._approved = set()
        for task in plan['tasks']:
            self.approve(task)

    def approve(self, task):
        validate_capacity_scope(task['method'],task['params'],self.symbols)
        self._approved.add(request_key(task['method'],task['params']))

    def __enter__(self):
        super().__enter__()
        self.meta['scope'] = CAPACITY_CAMPAIGN
        return self

    def fetch(self, method, params):
        validate_capacity_scope(method,params,self.symbols)
        return super().fetch(method,params)
