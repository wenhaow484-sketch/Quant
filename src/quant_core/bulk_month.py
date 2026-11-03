"""冻结六月整月清单和已验收缓存引用；计划不授予真实采集权限。"""
from dataclasses import replace
import hashlib
import json
import re
from pathlib import Path
from dataclasses import asdict

import duckdb
import pandas as pd

from .bulk_capacity import (PRICE_METHODS, capacity_settings, expected_for, load_capacity_pool,
                            quote_task)
from .bulk_dataset import DELISTINGS, IDENTITY_ALERTS
from .bulk_quality import validate_response
from .bulk_storage import query_bulk_pilot
from .bulk_tasks import bulk_settings, task_spec,POST_OPEN_FIELDS,POST_OPEN_VERIFIED_BATCH
from .config import within_root
from .interface_probe import PandaDataProbeProvider
from .lake import Lake, json_new, request_key, sha256
from .provider import ProviderError
from .research_cache import calendar_from_cache, read_cached_inputs
from .research_dataset import is_shsz_ashare
from .request_control import load_request_policy
from .market_period import month_bounds, is_market_plan

MONTH_CAMPAIGN = 'june_market_202306_v1'
MONTH_BUDGET = 14
MONTH_LIVE_CAMPAIGN = 'june_market_202306_v2'
MONTH_LIVE_BUDGET = 100
MONTH_POLICY = 'shsz-june-month-candidate-v1'
STATUS_METHODS = ('get_suspended_list', 'get_st_list')


def month_campaign(plan=None):
    campaign = (plan or {}).get('campaign', MONTH_CAMPAIGN)
    match = re.fullmatch(r'market_(\d{6})_v[1-9][0-9]*',campaign)
    if match and match[1] == (plan or {}).get('period','').replace('-',''):
        return campaign
    if not re.fullmatch(r'june_market_202306_v[1-9][0-9]*', campaign):
        raise ValueError('月campaign不在六月隔离命名范围')
    return campaign


def month_settings(settings, plan=None):
    return replace(settings, catalog=within_root(settings.warehouse, 'state/' + month_campaign(plan) + '.duckdb'))


def read_pool_review(settings, reference, *, period='2023-06'):
    path = within_root(settings.warehouse, reference['path'])
    if sha256(path) != reference['sha256']:
        raise ValueError('历史池差异审查报告哈希不符')
    review = json.loads(path.read_text(encoding='utf-8'))
    if (review.get('period') != period or type(review.get('expected_security_days')) is not int or
            review['expected_security_days'] <= 0 or type(review.get('confirmed_omitted_security_days')) is not int or
            review['confirmed_omitted_security_days'] < 0):
        raise ValueError('历史池差异审查范围不符')
    return review


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def read_reference(settings, reference):
    """只按显式批次及哈希读回，绝不寻找“最新”修订或扫描Raw目录。"""
    reader = object.__new__(Lake)
    reader.settings = settings
    record = reference['record']
    frame, meta = reader.read_raw(record)
    if (meta['batch_id'] != record['batch_id'] or meta['request_key'] != record['request_key'] or
            request_key(meta['method'], meta['params']) != record['request_key']):
        raise ValueError('缓存来源身份不符')
    if 'method' in reference and (meta['method'] != reference['method'] or meta['params'] != reference['params']):
        raise ValueError('缓存接口或参数不符，禁止混用普通与后复权')
    return frame, meta


def task_quality(task, pool, frame):
    quality = validate_response(task['method'], task['params'], expected_for(task, pool), frame)
    # 完全重复也不能在新月度完成门被静默去重；Raw继续原样保留。
    for finding in quality['findings']:
        if finding['check'] == 'exact_duplicate_rows':
            finding['severity'] = 'ERROR'
    if task['method'] == PRICE_METHODS[0] and {'volume','amount','low','high'}.issubset(frame):
        numeric = frame[['volume','amount','low','high']].apply(pd.to_numeric, errors='coerce')
        vwap = numeric.amount.div(numeric.volume.where(numeric.volume.gt(0)))
        bad = ((numeric.volume.gt(0) & ~vwap.between(numeric.low-.011, numeric.high+.011)) |
               (numeric.volume.eq(0) & numeric.amount.ne(0)))
        if bad.any():
            quality['findings'].append({'check': 'quantity_price_inconsistency', 'count': int(bad.sum()), 'severity': 'ERROR'})
    quality['pass'] = not any(f['severity'] == 'ERROR' for f in quality['findings'])
    return quality


def make_month_plan(pool, source, optimized, references, *, evidence, calendar, calendar_source,
                    unit_contract, validation_count=50):
    if (optimized.get('execution_authorized') is not False or optimized['source'] != source or
            not optimized.get('state_inputs_reusable') or optimized['batch_size'] != 1000):
        raise ValueError('容量优化计划与六月执行前提不符')
    dates = pd.DatetimeIndex(calendar)
    if len(dates) != 20 or set(pool.trade_date) != set(dates):
        raise ValueError('六月候选分母和已核验日历不一致')
    cached = set(optimized['cached_price_symbols'])
    remaining = set(optimized['remaining_price_symbols'])
    if cached & remaining or cached | remaining != set(pool.stock_code):
        raise ValueError('缓存/剩余股票分区不完整')
    tasks, roles, reuse = [], {}, []
    for ref in references:
        task = task_spec(ref['method'], ref['params'], expected_context=source)
        tasks.append(task)
        roles[task['task_id']] = 'cache'
        reuse.append(ref | {'task_id': task['task_id']})
    by_method = {}
    for method in PRICE_METHODS:
        part = [t for t in optimized['price_tasks'] if t['method'] == method]
        codes = [s for t in part for s in t['params']['symbol']]
        if len(codes) != len(set(codes)) or set(codes) != remaining:
            raise ValueError('剩余价格任务存在重叠或遗漏')
        by_method[method] = [t['task_id'] for t in part]
        tasks.extend(part)
        roles.update({t['task_id']: 'price' for t in part})
    # 各剩余批取等量锚点；两接口独立小批，不重复1000缓存部分。
    batches = [t['params']['symbol'] for t in optimized['price_tasks'] if t['method'] == PRICE_METHODS[0]]
    per_batch = max(1, validation_count // max(1, len(batches)))
    anchor_codes = sorted({s for b in batches for s in sorted(b, key=lambda c: fingerprint(c))[:per_batch]})
    checks = []
    for method in PRICE_METHODS:
        task = quote_task(method, anchor_codes, source, revision='june-month-independent-check-v1')
        tasks.append(task)
        roles[task['task_id']] = 'validation'
        checks.append(task['task_id'])
    identity = {'campaign': MONTH_CAMPAIGN, 'budget': MONTH_BUDGET, 'period': '2023-06',
                'policy_version': MONTH_POLICY, 'source': source, 'capacity_evidence': evidence,
                'calendar': [d.strftime('%Y%m%d') for d in dates], 'calendar_source': calendar_source,
                'expected_security_days': len(pool), 'historical_stock_count': int(pool.stock_code.nunique()),
                'cached_price_symbols': sorted(cached), 'remaining_price_symbols': sorted(remaining),
                'tasks': tasks, 'roles': roles, 'reuse': reuse, 'price_roots': by_method,
                'validation_tasks': checks, 'unit_contract': unit_contract,
                'identity_alerts': IDENTITY_ALERTS, 'known_delistings': DELISTINGS,
                'business_budget': {'body': len(optimized['price_tasks']), 'validation': 2,
                                    'failures_retries_or_split_extra': MONTH_BUDGET-len(optimized['price_tasks'])-2},
                'execution_authorized': False, 'research_ready': False}
    if identity['business_budget']['failures_retries_or_split_extra'] < 0:
        raise ValueError('基础清单超出14次预算')
    return identity | {'fingerprint': fingerprint(identity)}


def prepare_month_plan(settings, capacity_evidence, legacy_run):
    evidence_path = Path(capacity_evidence).resolve()
    if not evidence_path.is_relative_to(settings.reports):
        raise ValueError('容量证据必须位于配置reports目录')
    report = json.loads(evidence_path.read_text(encoding='utf-8'))
    if evidence_path.stem != 'bulk_capacity_evidence_' + fingerprint(report):
        raise ValueError('容量证据内容指纹不符')
    if (report['maximum_complete_batch_tested'] != 1000 or not report['largest_batch_repeated_consistently'] or
            len(report['checks']) != 16 or not all(c['pass'] for c in report['checks'].values())):
        raise ValueError('容量验收证据不足')
    pool, source = load_capacity_pool(settings)
    if (source != report['source'] or len(pool) != 100160 or pool.stock_code.nunique() != 5028):
        raise ValueError('冻结六月分母已改变，拒绝扩大或猜测计划')
    refs = []
    with duckdb.connect(str(capacity_settings(settings).catalog), read_only=True) as con:
        frozen = json.loads(con.execute('SELECT plan_json FROM capacity_campaigns WHERE campaign=?', [report['campaign']]).fetchone()[0])
        if frozen['fingerprint'] != report['plan_fingerprint']:
            raise ValueError('容量源campaign不符')
        selected = [next(o for o in report['observations'] if o['method'] == method and
                         o['requested_symbols'] == 1000 and o['revision'] == 'base') for method in PRICE_METHODS]
        selected += [next(o for o in report['market'] if o['method'] == method and o['role'] == 'market_unfiltered')
                     for method in STATUS_METHODS]
        reader = object.__new__(Lake)
        for item in selected:
            row = con.execute('SELECT * FROM raw_batches WHERE batch_id=?', [item['raw_batch_id']]).fetchone()
            if row is None:
                raise ValueError('容量缓存批次缺失')
            ref = {'method': item['method'], 'params': item['params'], 'record': reader._record(row),
                   'source_catalog': 'state/bulk_capacity_202306_v1.duckdb'}
            frame, _ = read_reference(settings, ref)
            task = task_spec(item['method'], item['params'], expected_context=source)
            if not task_quality(task, pool, frame)['pass']:
                raise ValueError('待复用缓存未通过月度读回质量门')
            refs.append(ref)
    cached = read_cached_inputs(settings, legacy_run)
    calendars = [(f, m) for f, m in cached if m['method'] == 'get_trade_cal']
    days = calendar_from_cache(calendars, required_range=('2023-06-01', '2023-06-30'))
    june = days[(days >= '2023-06-01') & (days <= '2023-06-30')]
    with duckdb.connect(str(bulk_settings(settings).catalog), read_only=True) as con:
        row = con.execute('SELECT quality_path,quality_sha256 FROM bulk_publications WHERE publication_id=?',
                          [source['publication_id']]).fetchone()
    quality_path = within_root(settings.warehouse, row[0])
    if sha256(quality_path) != row[1]:
        raise ValueError('原候选质量报告哈希不符')
    prior = json.loads(quality_path.read_text(encoding='utf-8'))
    contract = prior['unit_contract']
    if (contract.get('verified') is not True or not contract.get('evidence') or
            contract.get('volume_shares_scale') != 1 or contract.get('amount_cny_scale') != 1):
        raise ValueError('原单位验收前提不符，不猜测换算')
    plan = make_month_plan(pool, source, report['optimized_month_plan'], refs,
        evidence={'path': evidence_path.relative_to(settings.warehouse).as_posix(), 'sha256': sha256(evidence_path)},
        calendar=june, calendar_source={'legacy_run': legacy_run, 'evidence': [
            {'evidence_id': m['evidence_id'], 'sha256': m['evidence_hash']} for _, m in calendars]},
        unit_contract=contract)
    profiles = report['forecast']['measured_largest_batch_profiles']
    estimates = []
    for task in plan['tasks']:
        if plan['roles'][task['task_id']] == 'cache':
            continue
        rows = len(expected_for(task, pool)['keys'])
        profile = profiles[task['method']]
        estimates.append({'task_id': task['task_id'], 'role': plan['roles'][task['task_id']],
            'expected_security_days': rows,
            'response_body_bytes_estimate': round(rows*profile['response_body_bytes_per_row']),
            'request_body_bytes_estimate': round(profile['request_body_bytes_per_call']),
            'raw_parquet_bytes_estimate': round(rows*profile['raw_parquet_bytes_per_row'])})
    plan['traffic_plan'] = {'measurement_basis': 'capacity_1000_June_HTTP_body_profiles_scaled_not_billing',
        'requests': estimates,
        'base_http_body_bytes_estimate': sum(e['response_body_bytes_estimate']+e['request_body_bytes_estimate'] for e in estimates),
        'base_raw_parquet_bytes_estimate': sum(e['raw_parquet_bytes_estimate'] for e in estimates),
        'maximum_extra_attempts': 2, 'authentication_counts_separately_in_network_control': True,
        'supplier_billing_verified': False, 'client_policy': asdict(load_request_policy(settings))}
    plan['fingerprint'] = fingerprint({k:v for k,v in plan.items() if k != 'fingerprint'})
    return plan


def save_month_plan(settings, plan):
    path = settings.reports / ('june_month_plan_' + plan['fingerprint'] + '.json')
    settings.reports.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8')) != plan:
            raise ValueError('六月计划指纹冲突')
    else:
        json_new(path, plan)
    return path


def load_month_plan(settings, path):
    path = Path(path).resolve()
    if not path.is_relative_to(settings.reports):
        raise ValueError('六月计划必须位于配置reports目录')
    plan = json.loads(path.read_text(encoding='utf-8'))
    if is_market_plan(plan):
        from .market_month import load_market_price_plan
        return load_market_price_plan(settings,path)
    identity = {k: v for k, v in plan.items() if k != 'fingerprint'}
    campaign = month_campaign(plan)
    legacy = campaign == MONTH_CAMPAIGN
    budget_valid = type(plan['budget']) is int and (plan['budget'] == 14 if legacy else 1 <= plan['budget'] <= 1_000_000)
    if (fingerprint(identity) != plan['fingerprint'] or path.stem != 'june_month_plan_' + plan['fingerprint'] or
            not budget_valid or plan['period'] != '2023-06' or
            plan['execution_authorized'] is not False or plan['research_ready'] is not False):
        raise ValueError('六月计划身份或执行边界不符')
    if not legacy:
        parent = plan['supersedes']
        prior = within_root(settings.warehouse, parent['path'])
        if sha256(prior) != parent['sha256'] or json.loads(prior.read_text(encoding='utf-8'))['fingerprint'] != parent['fingerprint']:
            raise ValueError('旧冻结计划来源不符，禁止原地改变预算')
        review = read_pool_review(settings, plan['pool_review'])
        if review['source'] != plan['source'] or review['expected_security_days'] != plan['expected_security_days']:
            raise ValueError('审查报告对应另一历史池')
    evidence = within_root(settings.warehouse, plan['capacity_evidence']['path'])
    if sha256(evidence) != plan['capacity_evidence']['sha256']:
        raise ValueError('容量来源证据已改变')
    source = plan['source']
    if sha256(within_root(settings.warehouse, source['core_manifest'])) != source['core_sha256']:
        raise ValueError('冻结历史池清单已改变')
    pool = query_bulk_pilot(settings, 'SELECT * FROM pilot_core.universe', source['publication_id'])
    if len(pool) != plan['expected_security_days'] or pool.stock_code.nunique() != plan['historical_stock_count']:
        raise ValueError('源历史池规模不符')
    dates = pd.DatetimeIndex(pd.to_datetime(plan['calendar']))
    if len(dates) != 20 or dates.has_duplicates or not dates.is_monotonic_increasing or set(pool.trade_date) != set(dates):
        raise ValueError('冻结交易日历或候选池不符')
    cached = read_cached_inputs(settings, plan['calendar_source']['legacy_run'])
    calendars = [(f,m) for f,m in cached if m['method'] == 'get_trade_cal']
    proof = [{'evidence_id':m['evidence_id'],'sha256':m['evidence_hash']} for _,m in calendars]
    days = calendar_from_cache(calendars, required_range=('2023-06-01','2023-06-30'))
    if (proof != plan['calendar_source']['evidence'] or
            list(days[(days>='2023-06-01') & (days<='2023-06-30')]) != list(dates)):
        raise ValueError('冻结日历来源或内容已改变')
    for task in plan['tasks']:
        validate_month_scope(task['method'], task['params'], set(pool.stock_code), allow_status=plan['roles'][task['task_id']] == 'cache')
        if task != task_spec(task['method'], task['params'], expected_context=source, priority=task['priority'], revision=task['revision']):
            raise ValueError('任务预期来源或身份不符')
    for ref in plan['reuse']:
        frame, _ = read_reference(settings, ref)
        task = next(t for t in plan['tasks'] if t['task_id'] == ref['task_id'])
        if not task_quality(task, pool, frame)['pass']:
            raise ValueError('冻结缓存质量变化')
    return plan, pool


def supersede_month_plan(settings, prior_path, review_path, *, budget=100):
    """保留旧v1→v2派生格式；budget只作历史规划记录，旧输入和计数不改。"""
    if type(budget) is not int or not 1 <= budget <= 1_000_000:
        raise ValueError('非法历史规划数值')
    prior, _ = load_month_plan(settings, prior_path)
    if prior['campaign'] != MONTH_CAMPAIGN:
        raise ValueError('本轮v2只能从已验收v1派生，不能另起循环预算')
    review_path = Path(review_path).resolve()
    if not review_path.is_relative_to(settings.reports):
        raise ValueError('审查报告必须在配置reports内')
    review_ref = {'path': review_path.relative_to(settings.warehouse).as_posix(), 'sha256': sha256(review_path)}
    review = read_pool_review(settings, review_ref)
    if review['source'] != prior['source'] or review['expected_security_days'] != prior['expected_security_days']:
        raise ValueError('审查报告对应另一历史分母')
    plan = json.loads(json.dumps(prior))
    plan.update(campaign=MONTH_LIVE_CAMPAIGN, budget=budget, plan_version=2, pool_review=review_ref,
                supersedes={'path': Path(prior_path).resolve().relative_to(settings.warehouse).as_posix(),
                    'sha256': sha256(prior_path), 'fingerprint': prior['fingerprint'],
                    'campaign': prior['campaign'], 'budget': prior['budget']})
    minimum = plan['business_budget']['body'] + plan['business_budget']['validation']
    plan['business_budget']['failures_retries_or_split_extra'] = max(0,budget-minimum)
    plan.setdefault('traffic_plan',{})['maximum_extra_attempts'] = max(0,budget-minimum)
    plan['fingerprint'] = fingerprint({k:v for k,v in plan.items() if k != 'fingerprint'})
    return plan


def validate_month_scope(method, params, symbols, *, allow_status=False, plan=None,cached_identity_alias=False):
    request_key(method, params)
    if 'post_fields' in (plan or {}) and plan['post_fields']!=POST_OPEN_FIELDS:raise ProviderError('outside_month_scope')
    start,end=month_bounds(plan['period']) if is_market_plan(plan) else ('20230601','20230630')
    if (params.get('start_date'), params.get('end_date')) != (start,end):
        raise ProviderError('outside_month_scope')
    if allow_status and method in STATUS_METHODS and params == {'start_date': start, 'end_date': end}:
        return
    requested = params.get('symbol')
    allowed_symbols=set(symbols)
    if cached_identity_alias and (plan or {}).get('reuse_identity_alias_cache') and (plan or {}).get('source',{}).get('identity_resolution'):
        from .identity_alias import OLD,ALIAS
        if OLD in allowed_symbols:allowed_symbols.add(ALIAS)
    if method==PRICE_METHODS[1] and (plan or {}).get('post_fields') and isinstance(requested,list) and len(requested)>POST_OPEN_VERIFIED_BATCH:
        raise ProviderError('outside_verified_post_open_batch')
    if (method not in PRICE_METHODS or not isinstance(requested, list) or not 1 <= len(requested) <= 1000 or
            len(requested) != len(set(requested)) or not set(requested).issubset(allowed_symbols) or
            not all(map(is_shsz_ashare, requested)) or params.get('st') is not True or params.get('indicator') != '' or
            set(params) != {'symbol', 'start_date', 'end_date', 'fields', 'indicator', 'st'} or
            params['fields'] != ([] if method == PRICE_METHODS[0] else (plan or {}).get('post_fields',['symbol', 'date', 'close']))):
        raise ProviderError('outside_month_scope')


class MonthProvider(PandaDataProbeProvider):
    """项目长期授权下的冻结范围；认证、域名、速率和流量共用保护。"""
    def __init__(self, settings, plan, *, allow_http=True, remaining=None):
        super().__init__(settings, allow_http=allow_http)
        self.symbols = set(plan['cached_price_symbols']) | set(plan['remaining_price_symbols'])
        self.plan = plan
        self.campaign = month_campaign(plan)
        self.max_calls, self.timeout = None, 45
        self._approved = set()

    def approve(self, task):
        validate_month_scope(task['method'], task['params'], self.symbols,plan=self.plan)
        self._approved.add(request_key(task['method'], task['params']))

    def __enter__(self):
        super().__enter__()
        self.meta['scope'] = self.campaign
        return self

    def fetch(self, method, params):
        validate_month_scope(method, params, self.symbols,plan=self.plan)
        return super().fetch(method, params)
