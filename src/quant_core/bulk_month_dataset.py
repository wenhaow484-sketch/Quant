"""六月候选Core及逐日覆盖报告；只读Raw，不补价、不扩大历史分母。"""
import json

import duckdb
import numpy as np
import pandas as pd

from .bulk_capacity import PRICE_METHODS, PLAIN_FIELDS, expected_for
from .bulk_month import (MONTH_CAMPAIGN, MONTH_POLICY, STATUS_METHODS, month_settings,
                         read_reference, task_quality, read_pool_review, month_campaign)
from .bulk_tasks import TaskStore
from .lake import Lake
from .research_cache import _observations
from .research_dataset import KEY
from .market_period import is_market_plan

MONTH_TABLES = ('daily_prices', 'adjusted_close', 'status_daily', 'universe', 'coverage', 'window_status')
FIELDS = {PRICE_METHODS[0]: PLAIN_FIELDS, PRICE_METHODS[1]: ['close'],
          STATUS_METHODS[0]: ['is_suspended'], STATUS_METHODS[1]: ['is_st']}


def month_inputs(settings, plan):
    """只选冻结根任务的有效叶子；失败父Raw、校验Raw保留在来源报告中。"""
    tasks = {t['task_id']: t | {'status': 'PENDING', 'raw_batch_id': None} for t in plan['tasks']}
    edges, records, checks = {}, {}, {}
    path = month_settings(settings,plan).catalog
    if path.is_file():
        with duckdb.connect(str(path), read_only=True) as con:
            row = con.execute('SELECT plan_hash FROM month_plans WHERE campaign=?', [month_campaign(plan)]).fetchone()
            if not row or row[0] != plan['fingerprint']:
                raise ValueError('月台账与冻结计划不符')
            store = object.__new__(TaskStore)
            store.con, store.campaign = con, month_campaign(plan)
            tasks.update({t['task_id']: t for t in store.tasks()})
            for parent, child in con.execute('SELECT parent,child FROM month_edges ORDER BY ordinal').fetchall():
                edges.setdefault(parent, []).append(child)
            reader = object.__new__(Lake)
            records = {r[0]: reader._record(r) for r in con.execute('SELECT * FROM raw_batches').fetchall()}
            checks = {k: json.loads(v) for k, v in con.execute('SELECT check_id,detail_json FROM month_checks').fetchall()}
            used = store.used()
    else:
        used = 0
    for ref in plan['reuse']:
        task = tasks[ref['task_id']]
        if task['raw_batch_id'] is None:
            task.update(status='COMPLETED', raw_batch_id=ref['record']['batch_id'])
            records[ref['record']['batch_id']] = ref['record']
    leaves, visited = [], set()
    def visit(identifier, ancestors=()):
        if identifier in ancestors or identifier not in tasks:
            raise ValueError('月任务树循环或缺失')
        task = tasks[identifier]
        if identifier in edges:
            children = edges[identifier]
            parent_codes = task['params']['symbol']
            child_codes = [s for child in children for s in tasks[child]['params']['symbol']]
            if (len(children) != 2 or len(child_codes) != len(set(child_codes)) or set(child_codes) != set(parent_codes) or
                    any(tasks[c]['method'] != task['method'] or
                        (tasks[c]['params'] | {'symbol': parent_codes}) != task['params'] for c in children)):
                raise ValueError('月任务子树与父范围不符')
            for child in children:
                visit(child, ancestors + (identifier,))
        elif identifier not in visited:
            leaves.append(task)
            visited.add(identifier)
    roots = [r['task_id'] for r in plan['reuse']]
    roots += [i for method in PRICE_METHODS for i in plan['price_roots'][method]]
    for identifier in roots:
        visit(identifier)
    inputs, profiles = [], []
    reader = object.__new__(Lake)
    reader.settings = settings
    for task in leaves:
        if not task['raw_batch_id']:
            continue
        record = records.get(task['raw_batch_id'])
        if not record:
            raise ValueError('已关联Raw在台账中缺失')
        frame, meta = read_reference(settings, {'record': record})
        if meta['method'] != task['method'] or meta['params'] != task['params']:
            raise ValueError('构建Raw与任务参数不符')
        inputs.append((frame, meta, task, record))
    for task in tasks.values():
        profiles.append({'task_id': task['task_id'], 'method': task['method'], 'status': task['status'],
                         'raw_batch_id': task['raw_batch_id'], 'role': plan['roles'].get(task['task_id'], 'split_child'),
                         'quality': task.get('quality'), 'category': task.get('category'),
                         'attempts': task.get('attempts', 0), 'is_leaf': task['task_id'] not in edges,
                         'params': task['params']})
    complete = all(tasks[i]['status'] == 'COMPLETED' for i in roots + plan['validation_tasks'])
    complete &= all(task['status'] == 'COMPLETED' for task in leaves)
    controls = all(checks.get('independent:' + method, {}).get('pass') for method in PRICE_METHODS)
    if plan.get('post_fields'):
        controls=all(checks.get('independent:'+tasks[i]['method']+':'+i,{}).get('pass') for i in plan['validation_tasks'])
    return inputs, profiles, used, bool(complete and controls), checks


def build_month_candidate(settings, plan, pool):
    records, profiles, used, execution_complete, checks = month_inputs(settings, plan)
    pool_review = read_pool_review(settings,plan['pool_review'],period=plan['period']) if plan.get('pool_review') else None
    known_delistings = dict(plan['known_delistings'])
    known_listings = {}
    from .month_lifecycle import lifecycle_addendum
    addendum=addendum_reference=None
    if month_settings(settings,plan).catalog.is_file():
        with duckdb.connect(str(month_settings(settings,plan).catalog),read_only=True) as con:
            addendum,addendum_reference=lifecycle_addendum(settings,plan,con)
    # 官方生命周期仅用于诊断/准入阻断，不按后来退市情况筛除历史样本。
    for fact in (pool_review or {}).get('facts_used',[])+(addendum or {}).get('facts_used',[]):
        if fact['kind'] == 'delisted':known_delistings[fact['stock_code']] = fact['date']
        if fact['kind'] == 'listed':known_listings[fact['stock_code']] = fact['date']
    dates = pd.DatetimeIndex(pd.to_datetime(plan['calendar']))
    pool = pool.copy().sort_values(KEY).reset_index(drop=True)
    if pool.duplicated(KEY).any() or len(pool) != plan['expected_security_days'] or set(pool.trade_date) != set(dates):
        raise ValueError('六月历史分母或日历不完整')
    buckets = {m: [] for m in FIELDS}
    provenance, raw_quality, outside, duplicate_keys, raw_extras = [], [], {}, {}, {m: [] for m in FIELDS}
    for frame, meta, task, record in records:
        quality = task_quality(task, pool, frame)
        raw_quality.append({'task_id': task['task_id'], 'batch_id': meta['batch_id'], 'quality': quality})
        enriched = meta | {'evidence_id': meta['batch_id']}
        if {'symbol', 'date'}.issubset(frame):
            raw_keys = pd.DataFrame({'stock_code': frame.symbol,
                'trade_date': pd.to_datetime(frame.date.astype(str), format='mixed')})
            extra_keys = raw_keys.loc[~pd.MultiIndex.from_frame(raw_keys).isin(pd.MultiIndex.from_frame(pool[KEY]))]
            raw_extras[meta['method']].extend(extra_keys.assign(
                trade_date=extra_keys.trade_date.dt.strftime('%Y%m%d')).values.tolist())
        if set(['symbol', 'date'] + FIELDS[meta['method']]).issubset(frame):
            obs = _observations(frame, enriched, FIELDS[meta['method']])
            buckets[meta['method']].append(obs)
        provenance.append({'method': meta['method'], 'batch_id': meta['batch_id'],
                           'task_id': task['task_id'], 'manifest_sha256': record['manifest_sha256'],
                           'parquet_sha256': meta['parquet_sha256'], 'fetched_at': meta['fetched_at'],
                           'manifest_path': record['manifest_path'], 'rows': len(frame)})
    expected = pd.MultiIndex.from_frame(pool[KEY])
    normalized = {}
    for method, values in FIELDS.items():
        combined = pd.concat(buckets[method], ignore_index=True) if buckets[method] else pd.DataFrame(
            {'stock_code': pd.Series(dtype='str'), 'trade_date': pd.Series(dtype='datetime64[ns]'),
             **{c: pd.Series(dtype='object') for c in values}, 'evidence_id': pd.Series(dtype='str'),
             'observed_at': pd.Series(dtype='str')})
        dupe = combined.duplicated(KEY, keep=False)
        duplicate_keys[method] = combined.loc[dupe, KEY].drop_duplicates().assign(
            trade_date=lambda f: f.trade_date.dt.strftime('%Y%m%d')).values.tolist()
        actual = pd.MultiIndex.from_frame(combined[KEY])
        extra = combined.loc[~actual.isin(expected), KEY].drop_duplicates()
        outside[method] = [list(k) for k in sorted(set(map(tuple, raw_extras[method])))]
        # 仅为诊断连接暂取首行；任何重复都阻断候选发布，不把后值覆盖当成功。
        selected = combined.loc[actual.isin(expected)].drop_duplicates(KEY, keep='first').copy()
        selected['observed_at'] = pd.to_datetime(selected.observed_at, utc=True)
        normalized[method] = selected
    plain, post, suspended, st = [normalized[m] for m in (*PRICE_METHODS, *STATUS_METHODS)]
    matrix = pool[KEY].copy()
    for name, frame in [('plain', plain), ('post', post), ('suspension', suspended), ('st', st)]:
        matrix[name + '_present'] = pd.MultiIndex.from_frame(matrix[KEY]).isin(pd.MultiIndex.from_frame(frame[KEY]))
    state = pool[KEY].merge(suspended, on=KEY, how='left', validate='one_to_one').rename(
        columns={'evidence_id': 'suspension_raw_batch_id', 'observed_at': 'suspension_observed_at'})
    state = state.merge(st, on=KEY, how='left', validate='one_to_one').rename(
        columns={'evidence_id': 'st_raw_batch_id', 'observed_at': 'st_observed_at'})
    for field in ('is_suspended', 'is_st'):
        state[field] = state[field].astype('boolean')
    state['identity_warning'] = pool.identity_warning.to_numpy()
    state['known_later_delisted'] = state.stock_code.isin(known_delistings)
    state['outside_known_lifecycle'] = False
    for code, day in known_delistings.items():
        state.loc[state.stock_code.eq(code) & state.trade_date.ge(day), 'outside_known_lifecycle'] = True
    for code, day in known_listings.items():
        state.loc[state.stock_code.eq(code) & state.trade_date.lt(day), 'outside_known_lifecycle'] = True
    joined = plain.merge(state[KEY + ['is_suspended']], on=KEY, how='left', validate='one_to_one')
    flags = joined.trade_status.astype(str)
    conflicts = ((flags.eq('1') & joined.is_suspended.eq(False)) |
                 (flags.eq('0') & joined.is_suspended.eq(True))).fillna(False)
    conflict_keys = joined.loc[conflicts, KEY].assign(trade_date=lambda f: f.trade_date.dt.strftime('%Y%m%d')).values.tolist()
    numbers = plain[['volume', 'amount', 'low', 'high']].apply(pd.to_numeric, errors='coerce')
    vwap = numbers.amount.div(numbers.volume.where(numbers.volume.gt(0)))
    quantity_bad = ((numbers.volume.gt(0) & ~vwap.between(numbers.low-.011, numbers.high+.011)) |
                    (numbers.volume.eq(0) & numbers.amount.ne(0))).fillna(False)
    core_plain = plain.rename(columns={'volume': 'volume_native', 'amount': 'amount_native',
                                     'trade_status': 'trade_status_native', 'evidence_id': 'raw_batch_id'})
    contract = plan['unit_contract']
    verified = contract.get('verified') is True and bool(contract.get('evidence'))
    core_plain['volume_shares'] = pd.to_numeric(core_plain.volume_native, errors='coerce').where(verified & ~quantity_bad)
    core_plain['amount_cny'] = pd.to_numeric(core_plain.amount_native, errors='coerce').where(verified & ~quantity_bad)
    core_plain['units_verified'] = verified & ~quantity_bad
    core_plain['units_verification_scope'] = 'sample_cross_checked_candidate_only'
    core_plain['quantity_anomaly'] = quantity_bad
    core_plain['price_adjustment'] = 'pandadata_daily_unadjusted_candidate'
    identity = pool.set_index(KEY).identity_warning
    core_plain['identity_warning'] = pd.MultiIndex.from_frame(core_plain[KEY]).map(identity).to_numpy()
    core_post = post.rename(columns={'close': 'close_post', 'evidence_id': 'raw_batch_id'}).copy()
    core_post['price_adjustment'] = 'pandadata_post'
    core_post['identity_warning'] = pd.MultiIndex.from_frame(core_post[KEY]).map(identity).to_numpy()
    if 'security_id' in pool:
        if pool.duplicated(['security_id','trade_date']).any():raise ValueError('稳定证券身份重复')
        identities=pool.set_index(KEY)
        for table in (core_plain,core_post,state):
            for column in ('security_id','identity_source_symbols','identity_resolution_id'):
                table[column]=pd.MultiIndex.from_frame(table[KEY]).map(identities[column]).to_numpy()
    # 新状态不能扩大分母；历史身份及原T/S证据随冻结universe保留。
    source_status = ('is_suspended','is_st','suspension_evidence_id','suspension_observed_at',
                     'st_evidence_id','st_observed_at')
    universe = pool.rename(columns={c:'source_'+c for c in source_status if c in pool}).merge(
        state[KEY + ['is_suspended','is_st','suspension_raw_batch_id','suspension_observed_at',
                     'st_raw_batch_id','st_observed_at']], on=KEY, how='left', validate='one_to_one').rename(
        columns={'suspension_raw_batch_id':'suspension_evidence_id','st_raw_batch_id':'st_evidence_id'})
    if 'entry_candidate' in universe:
        universe.loc[universe.identity_warning | universe.is_suspended.eq(True).fillna(False), 'entry_candidate'] = False
    missing = {}
    for name in ('plain', 'post', 'suspension', 'st'):
        part = matrix.loc[~matrix[name + '_present'], KEY]
        missing[name] = part.assign(trade_date=part.trade_date.dt.strftime('%Y%m%d')).values.tolist()
    awaiting_download, failed_requests, unexplained = {}, {}, {}
    for name, method in zip(('plain','post','suspension','st'), (*PRICE_METHODS,*STATUS_METHODS)):
        absent = set(map(tuple, missing[name]))
        pending_keys, failed_keys = set(), set()
        if absent:
            for profile in profiles:
                if (profile['method'] != method or not profile['is_leaf'] or
                        profile['role'] == 'validation' or profile['raw_batch_id']):
                    continue
                keys = set(map(tuple, expected_for(profile, pool)['keys'])) & absent
                if profile['attempts'] == 0:
                    pending_keys.update(keys)
                else:
                    failed_keys.update(keys)
        awaiting_download[name] = len(pending_keys)
        failed_requests[name] = len(failed_keys)
        unexplained[name] = [list(k) for k in sorted(absent-pending_keys-failed_keys)]
    matrix['status_conflict'] = pd.MultiIndex.from_frame(matrix[KEY]).isin(pd.MultiIndex.from_frame(joined.loc[conflicts, KEY]))
    coverage = matrix.groupby('trade_date', as_index=False).agg(
        historical_candidate_stock_count=('stock_code', 'nunique'), expected_security_days=('stock_code', 'size'),
        actual_plain_stocks=('plain_present', 'sum'), actual_plain_security_days=('plain_present', 'sum'),
        actual_post_stocks=('post_present', 'sum'), actual_post_security_days=('post_present', 'sum'),
        suspension_status_keys=('suspension_present', 'sum'), st_status_keys=('st_present', 'sum'),
        status_conflicts=('status_conflict', 'sum'))
    for field in ('plain', 'post'):
        coverage[field + '_candidate_coverage'] = coverage['actual_' + field + '_security_days'] / coverage.expected_security_days
    windows = pool[KEY + ['identity_warning']].copy()
    windows['mom_20'] = np.nan
    windows['label_20'] = np.nan
    windows['momentum_window_status'] = 'missing_prior_context' if is_market_plan(plan) else 'missing_pre_june_history'
    windows['label_window_status'] = 'missing_future_context' if is_market_plan(plan) else 'missing_post_june_history'
    tables = {'daily_prices': core_plain, 'adjusted_close': core_post, 'status_daily': state,
              'universe': universe, 'coverage': coverage, 'window_status': windows}
    for table in tables.values():
        table['research_ready'] = False
    later_delisted = []
    for code, effective in sorted(known_delistings.items()):
        expected_count = int(pool.stock_code.eq(code).sum())
        later_delisted.append({'stock_code': code, 'known_delisting_date': effective,
            'expected_security_days': expected_count, 'actual_plain_security_days': int(plain.stock_code.eq(code).sum()),
            'actual_post_security_days': int(post.stock_code.eq(code).sum())})
    membership_conflicts = int((universe.in_trade_list & universe.is_suspended.eq(True).fillna(False)).sum())
    raw_pass = all(q['quality']['pass'] for q in raw_quality)
    structural = bool(execution_complete and raw_pass and not any(missing.values()) and not any(duplicate_keys.values()) and
                      not conflict_keys and not membership_conflicts and not quantity_bad.any() and verified)
    if pool_review and pool_review['confirmed_omitted_security_days']:
        structural = False
    lifecycle_conflicts = state.loc[state.outside_known_lifecycle,KEY]
    if len(lifecycle_conflicts):structural = False
    report = {'policy_version': plan.get('policy_version',MONTH_POLICY), 'plan_fingerprint': plan['fingerprint'], 'campaign': month_campaign(plan),
        'period': plan['period'], 'research_ready': False, 'structural_pass': structural, 'execution_complete': execution_complete,
        'used_business_calls': used, 'budget': plan['budget'], 'historical_stock_count': int(pool.stock_code.nunique()),
        'expected_security_days': len(pool), 'core_rows': {k: len(v) for k, v in tables.items()},
        'actual_plain_security_days': len(plain), 'actual_post_security_days': len(post),
        'missing_keys': missing, 'missing_key_counts': {k: len(v) for k, v in missing.items()},
        'awaiting_download_key_counts': awaiting_download,
        'failed_or_unknown_request_missing_key_counts': failed_requests,
        'unexplained_missing_keys': unexplained,
        'duplicate_keys': duplicate_keys, 'outside_candidate_keys': outside,
        'raw_quality': raw_quality, 'task_profiles': profiles, 'independent_checks': checks,
        'status_conflict_keys': conflict_keys, 'membership_status_conflicts': membership_conflicts,
        'quantity_anomalies': int(quantity_bad.sum()), 'known_later_delisted_coverage': later_delisted,
        'known_lifecycle_conflict_keys': lifecycle_conflicts.assign(
            trade_date=lifecycle_conflicts.trade_date.dt.strftime('%Y%m%d')).values.tolist(),
        'later_delisted_population_completeness_verified': False,
        'identity_warning_rows': int(pool.identity_warning.sum()),
        'identity_quarantined_codes': sorted(set(pool.loc[pool.identity_warning, 'stock_code'])),
        'unit_contract': contract, 'inputs': provenance,
        'source': plan['source'], 'calendar_source': plan['calendar_source'],
        'daily_coverage': json.loads(coverage.to_json(orient='records', date_format='iso')),
        'market_completeness_verified': False,
        'pool_review': plan.get('pool_review'),
        'lifecycle_addendum':addendum_reference,
        'confirmed_pool_omitted_security_days': pool_review['confirmed_omitted_security_days'] if pool_review else None,
        'limitations': ['coverage_is_relative_to_frozen_T_union_S_not_vendor_market_total',
                        'only_known_delisting_evidence_not_all_future_delistings',
                        'identity_backfill_quarantined_for_research',
                        'no_context_month_prices_used' if is_market_plan(plan) else 'no_May_or_July_prices_used',
                        'twenty_session_features_and_labels_remain_missing',
                        'sample_unit_evidence_not_global_accuracy_or_PIT_verification']}
    return tables, report
