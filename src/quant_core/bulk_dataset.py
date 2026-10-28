"""批量试点的离线标准化、跨请求核验与全月计划；不调用供应商。"""
import json
import math
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .bulk_quality import validate_response
from .bulk_tasks import CAMPAIGN, PILOT_SYMBOLS, TaskStore, bulk_settings, monthly_quote_tasks
from .config import within_root
from .lake import Lake, request_key, sha256
from .research_cache import _observations, calendar_from_cache, read_cached_inputs
from .research_dataset import (KEY, build_research_dataset, build_universe,
                               compare_return_versions, resolve_observations)

BULK_POLICY = 'shsz-bulk-pilot-v1'
CORE_TABLES = ('daily_prices', 'adjusted_close', 'status_daily', 'universe', 'coverage')
IDENTITY_ALERTS = [{'stock_code': '302132.SZ', 'previous_code': '300114.SZ', 'effective_date': '2025-02-17',
                    'source': 'https://www.cnindex.com.cn/zh_information/notices_news/2025/202502/P020250212310734081331.pdf'}]
DELISTINGS = {'002411.SZ': '2023-07-12'}


def completed_inputs(settings):
    """只读批量 catalog；所有已注册任务及 Raw 都须完成且重新校验通过。"""
    with duckdb.connect(str(bulk_settings(settings).catalog), read_only=True) as con:
        store = object.__new__(TaskStore)
        store.con, store.campaign = con, CAMPAIGN
        tasks = store.tasks()
        if not tasks or any(t['status'] != 'COMPLETED' for t in tasks):
            raise ValueError('批量任务未全部通过，拒绝发布新快照')
        reader = object.__new__(Lake)
        reader.settings, reader.con = settings, con
        records = []
        for task in tasks:
            row = con.execute('SELECT * FROM raw_batches WHERE batch_id=?', [task['raw_batch_id']]).fetchone()
            if row is None:
                raise ValueError('缺少任务原始批次')
            record = reader._record(row)
            frame, meta = reader.read_raw(record)
            if request_key(meta['method'], meta['params']) != request_key(task['method'], task['params']):
                raise ValueError('任务与Raw请求身份不符')
            quality = validate_response(task['method'], task['params'], task['expected'], frame)
            if not quality['pass']:
                raise ValueError('任务读回质量失败，拒绝发布')
            meta = meta | {'evidence_id': meta['batch_id'], 'evidence_hash': record['manifest_sha256']}
            records.append((frame, meta, task))
        usage = con.execute('SELECT count(*) FROM api_attempts WHERE campaign=?', [CAMPAIGN]).fetchone()[0]
    return records, usage


def compare_units(plain, references):
    """外部不复权日线以手/元记录；只接受有原值及文件哈希的有限核验。"""
    checks = []
    for ref in references:
        selected = plain.loc[plain.stock_code.eq(ref['stock_code']) & plain.trade_date.eq(pd.Timestamp(ref['date']))]
        check = {'stock_code': ref['stock_code'], 'date': str(ref['date']), 'pass': False,
                 'external_sha256': ref['external_sha256'], 'native_evidence_id': ref['native_evidence_id']}
        if len(selected) == 1:
            row = selected.iloc[0]
            check['native_evidence_id'] = row.evidence_id
            native = np.array([row.volume, row.amount, row.open, row.high, row.low, row.close], dtype=float)
            external = np.array([ref['volume_lots'] * 100, ref['amount_cny'], ref['open'], ref['high'], ref['low'], ref['close']], dtype=float)
            # 手数整数及供应商浮点数可能舍入；误差容限远小于100倍/万元等单位差异。
            tolerance = np.array([100., max(2., abs(external[1]) * 1e-6), .011, .011, .011, .011])
            check['pass'] = bool(np.isfinite(native).all() and np.isfinite(external).all() and
                                 (np.abs(native - external) <= tolerance).all())
            check['volume_abs_error_shares'] = float(abs(native[0] - external[0])) if np.isfinite(native[0]) else None
            check['amount_relative_error'] = float(abs(native[1] - external[1]) / max(1., abs(external[1]))) if np.isfinite(native[1]) else None
        checks.append(check)
    # 本阶段验收范围是字段单位的有界交叉核验，不能据此证明全部历史记录准确。
    diverse = len({r['stock_code'] for r in references}) >= 3 and len({str(r['date'])[:4] for r in references}) >= 2
    verified = bool(diverse and len(checks) >= 4 and all(c['pass'] for c in checks))
    return {'verified': verified, 'scope': 'sample_cross_checked_candidate_only', 'checks': checks,
            'evidence': sorted({r['external_sha256'] for r in references}),
            'volume_shares_scale': 1., 'amount_cny_scale': 1., 'global_accuracy_verified': False}


def external_unit_inputs(settings, legacy_run, path):
    """复用已保存公开HTTPS核验响应和旧PandaData年样本，绝不自动联网。"""
    if path is None:
        return [], []
    path = Path(path).resolve()
    external = json.loads(path.read_text(encoding='utf-8'))
    digest = sha256(path)
    root = within_root(settings.data_root, 'reports/pandadata/' + legacy_run)
    manifest = json.loads((root / 'audit_manifest.json').read_text(encoding='utf-8'))
    old_frames = []
    native_evidence = {}
    for year in (2021, 2022):
        name = 'daily_000001.SZ_' + str(year)
        relative = 'raw/' + name + '.json'
        file = within_root(root, relative)
        hashed = sha256(file)
        if hashed != manifest['files'][relative]:
            raise ValueError('单位核验旧Raw哈希不符')
        saved = json.loads(file.read_text(encoding='utf-8'))
        if saved['call']['method'] != 'get_stock_daily':
            raise ValueError('单位核验接口错误')
        meta = {'method': 'get_stock_daily', 'params': saved['call']['params'],
                'evidence_id': 'legacy:' + name + ':' + hashed, 'fetched_at': saved['call']['recorded_at']}
        old_frames.append(_observations(pd.DataFrame(**saved['frame']), meta, ['open', 'high', 'low', 'close', 'volume', 'amount']))
        native_evidence[year] = meta['evidence_id']
    references = []
    for item in external:
        if item['status'] != 'success' or item['source'] != 'eastmoney_https' or item['adjustment'] != 'unadjusted':
            continue
        for row in item['rows']:
            if pd.Timestamp(row[0]) != pd.Timestamp(item['date']):
                raise ValueError('外部核验响应日期不符')
            references.append({'stock_code': item['stock_code'], 'date': row[0], 'open': float(row[1]),
                'close': float(row[2]), 'high': float(row[3]), 'low': float(row[4]), 'volume_lots': float(row[5]),
                'amount_cny': float(row[6]), 'external_sha256': digest,
                'native_evidence_id': native_evidence.get(pd.Timestamp(row[0]).year, 'current_pilot_raw')})
    return old_frames, references


def _key_set(frame):
    return set(map(tuple, frame[KEY].itertuples(index=False, name=None)))


def build_bulk_pilot(settings, legacy_run, *, unit_evidence=None):
    records, calls = completed_inputs(settings)
    cached = read_cached_inputs(settings, legacy_run)
    calendar = calendar_from_cache([(f, m) for f, m in cached if m['method'] == 'get_trade_cal'],
                                   required_range=('2023-05-01', '2023-07-31'))
    june = calendar[(calendar >= '2023-06-01') & (calendar <= '2023-06-30')]
    if len(june) != 20:
        raise ValueError('六月日历不完整')
    fields = {'get_trade_list': [], 'get_suspended_list': ['is_suspended'], 'get_st_list': ['is_st'],
              'get_stock_daily_post': ['close'],
              'get_stock_daily': ['open', 'high', 'low', 'close', 'pre_close', 'volume', 'amount', 'trade_status', 'limit_up', 'limit_down']}
    buckets = {name: [] for name in fields}
    provenance, profiles, market_s, market_t = [], [], [], []
    for frame, meta, task in records:
        method = meta['method']
        obs = _observations(frame, meta, fields[method])
        buckets[method].append(obs)
        provenance.append({'method': method, 'evidence_id': meta['evidence_id'], 'sha256': meta['evidence_hash']})
        file = within_root(settings.warehouse, meta['parquet_path'])
        profiles.append({'method': method, 'rows': len(frame), 'raw_bytes': file.stat().st_size,
                         'symbols': len(meta['params'].get('symbol', [])), 'task_id': task['task_id']})
        if method == 'get_trade_list':
            market_t.append(obs)
        elif method == 'get_suspended_list' and not meta['params'].get('symbol'):
            market_s.append((obs, meta))
    frames = {k: pd.concat(v, ignore_index=True) for k, v in buckets.items()}
    coverage = pd.DataFrame({'trade_date': june, 'trade_market_response': True, 'suspended_market_response': True})
    traded = resolve_observations(frames['get_trade_list'], [])
    if set(traded.trade_date) != set(june):
        raise ValueError('缺少六月名单日期')
    s = resolve_observations(frames['get_suspended_list'], ['is_suspended'])
    st = resolve_observations(frames['get_st_list'], ['is_st'])
    universe = build_universe(traded, s.loc[s.trade_date.isin(june)], st.loc[st.trade_date.isin(june)], coverage,
                              identity_alerts=IDENTITY_ALERTS)
    plain = resolve_observations(frames['get_stock_daily'], fields['get_stock_daily'])
    post = resolve_observations(frames['get_stock_daily_post'], ['close'])

    anchor_checks = []
    month_s = next(f for f, m in market_s if m['params']['start_date'] == '20230601' and m['params']['end_date'] == '20230630')
    day_s = next(f for f, m in market_s if m['params']['start_date'] == m['params']['end_date'])
    anchor_checks.append({'check': 'market_s_month_vs_single_june01',
                          'differences': len(_key_set(month_s.loc[month_s.trade_date.eq('2023-06-01')]) ^ _key_set(day_s))})
    for method, current in [('get_trade_list', traded), ('get_suspended_list', month_s)]:
        prior = [(f, m) for f, m in cached if m['method'] == method and not m['params'].get('symbol') and
                 (m['params'].get('date') == '20230619' or m['params'].get('start_date') == m['params'].get('end_date') == '20230619')]
        if not prior:
            raise ValueError('缺少六月十九日单日核验缓存')
        f, m = max(prior, key=lambda item: item[1]['fetched_at'])
        old = _observations(f, m, [] if method == 'get_trade_list' else ['is_suspended'])
        anchor_checks.append({'check': method + '_batch_vs_cached_single_june19',
                              'differences': len(_key_set(current.loc[current.trade_date.eq('2023-06-19')]) ^ _key_set(old))})
        provenance.append({'method': method, 'evidence_id': m['evidence_id'], 'sha256': m['evidence_hash']})
    sample_s = s.loc[s.stock_code.isin(PILOT_SYMBOLS) & s.trade_date.isin(june) & s.is_suspended.eq(True)]
    market_sample_s = month_s.loc[month_s.stock_code.isin(PILOT_SYMBOLS)]
    anchor_checks.append({'check': 'sample_status_vs_market_s', 'differences': len(_key_set(sample_s) ^ _key_set(market_sample_s))})
    # 两只/七只批量的重叠值逐列对照，不把返回行数相等当作内容相等。
    probes = [f for f, m, t in records if m['method'] == 'get_stock_daily' and len(m['params']['symbol']) == 2]
    larger = [f for f, m, t in records if m['method'] == 'get_stock_daily' and len(m['params']['symbol']) == 7 and m['params']['start_date'] == '20230601']
    a = probes[0].set_index(['symbol', 'date']).sort_index()
    b = larger[0].set_index(['symbol', 'date']).reindex(a.index)[a.columns]
    anchor_checks.append({'check': 'plain_two_vs_seven_symbols', 'differences': int((a.ne(b) & ~(a.isna() & b.isna())).any(axis=1).sum())})
    if any(c['differences'] for c in anchor_checks):
        raise ValueError('跨请求核验存在差异，保留Raw并停止发布')

    old_frames, references = external_unit_inputs(settings, legacy_run, unit_evidence)
    native_units = pd.concat([plain] + old_frames, ignore_index=True)
    contract = compare_units(native_units, references)
    if unit_evidence:
        provenance.append({'method': 'independent_unit_evidence', 'sha256': sha256(unit_evidence)})
        provenance.extend({'method': 'get_stock_daily_unit_reference', 'evidence_id': str(f.evidence_id.iloc[0])} for f in old_frames)
    status = s.rename(columns={'evidence_id': 'suspension_evidence_id', 'observed_at': 'suspension_observed_at'})
    status = status.merge(st.rename(columns={'evidence_id': 'st_evidence_id', 'observed_at': 'st_observed_at'}),
                          on=KEY, how='outer', validate='one_to_one')
    status = status.loc[status.stock_code.isin(PILOT_SYMBOLS)].copy()
    status['outside_confirmed_lifecycle'] = False
    for code, day in DELISTINGS.items():
        status.loc[status.stock_code.eq(code) & status.trade_date.ge(day), 'outside_confirmed_lifecycle'] = True
    joined = plain.merge(status[KEY + ['is_suspended']], on=KEY, how='left', validate='one_to_one')
    flags = joined.trade_status.astype(str)
    conflicts = ((flags.eq('1') & joined.is_suspended.eq(False)) | (flags.eq('0') & joined.is_suspended.eq(True))).fillna(False)
    unknown_enums = ~flags.isin(['0', '1'])
    # 量额单位通过后还逐行检查隐含成交均价；异常行只保留Raw，标准值不强填。
    vwap = plain.amount.div(plain.volume.where(plain.volume.gt(0)))
    quantity_bad = plain.volume.gt(0) & ~vwap.between(plain.low - .011, plain.high + .011)
    quantity_bad |= plain.volume.eq(0) & plain.amount.ne(0)
    contract['row_anomalies'] = int(quantity_bad.sum())
    dataset = build_research_dataset(post, plain, s, st, universe, calendar, symbols=PILOT_SYMBOLS,
        start='2023-06-01', end='2023-06-30', data_cutoff='2023-07-31', delistings=DELISTINGS, unit_contract=contract)
    bad_keys = pd.MultiIndex.from_frame(plain.loc[quantity_bad, KEY])
    # 异常量额会污染滚动活跃度窗口，因此重新计算时令这些原值未知。
    if len(bad_keys):
        filtered = plain.copy()
        filtered.loc[quantity_bad, ['volume', 'amount']] = np.nan
        dataset = build_research_dataset(post, filtered, s, st, universe, calendar, symbols=PILOT_SYMBOLS,
            start='2023-06-01', end='2023-06-30', data_cutoff='2023-07-31', delistings=DELISTINGS, unit_contract=contract)
    core_plain = plain.rename(columns={'trade_status': 'trade_status_native', 'evidence_id': 'raw_batch_id'}).copy()
    accepted = bool(contract['verified'])
    core_plain['volume_shares'] = plain.volume.where(accepted & ~quantity_bad)
    core_plain['amount_cny'] = plain.amount.where(accepted & ~quantity_bad)
    core_plain['units_verified'] = accepted & ~quantity_bad
    core_plain['quantity_anomaly'] = quantity_bad
    core_plain['price_adjustment'] = 'pandadata_daily_unadjusted_candidate'
    core_plain = core_plain.drop(columns=['volume', 'amount'])
    core_post = post.rename(columns={'close': 'close_post', 'evidence_id': 'raw_batch_id'}).copy()
    core_post['price_adjustment'] = 'pandadata_post'
    tables = {'daily_prices': core_plain, 'adjusted_close': core_post, 'status_daily': status,
              'universe': universe, 'coverage': coverage}
    for table in tables.values():
        table['research_ready'] = False
    # Mart不永久复制Core价量；特征、标签、状态及其来源足够复现，原值经Core/Raw连接。
    mart = dataset.drop(columns=[c for c in dataset if c.endswith('_native')] + ['volume_shares', 'amount_cny', 'close_post'])
    prior_post = []
    for f, m in cached:
        if m['method'] == 'get_stock_daily_post':
            old = _observations(f, m, ['close'])
            if len(old):
                prior_post.append((old, m))
    comparisons = []
    for old, meta in prior_post:
        checks = compare_return_versions(old, post, calendar)
        if any(c['pairs'] > 0 and c['horizon'] == 20 for c in checks):
            comparisons.append({'earlier': meta['evidence_id'], 'earlier_observed_at': meta['fetched_at'],
                                'later_observed_at': post.observed_at.max().isoformat(), 'checks': checks})
            provenance.append({'method': meta['method'], 'evidence_id': meta['evidence_id'], 'sha256': meta['evidence_hash']})
    for f, m in cached:
        if m['method'] == 'get_trade_cal':
            provenance.append({'method': m['method'], 'evidence_id': m['evidence_id'], 'sha256': m['evidence_hash']})
    verified_keys = [_key_set(f) for f in (plain, post, s, st)]
    cached_symbols = [code for code in PILOT_SYMBOLS if all(
        _key_set(universe.loc[universe.stock_code.eq(code)]).issubset(keys) for keys in verified_keys)]
    code_flags = universe.groupby('stock_code').agg(trade_seen=('in_trade_list', 'any'),
                                                    suspension_days=('in_suspended_list', 'sum'))
    report = {'policy_version': BULK_POLICY, 'research_ready': False, 'used_business_calls': calls,
        'symbols': PILOT_SYMBOLS, 'core_rows': {k: len(v) for k, v in tables.items()}, 'mart_rows': len(mart),
        'anchor_checks': anchor_checks, 'unit_contract': contract, 'input_profiles': profiles,
        'unknown_trade_status_enums': int(unknown_enums.sum()), 'status_conflicts': int(conflicts.sum()),
        'membership_overlap': int(universe.membership_overlap.sum()),
        'june_cached_symbols': sorted(cached_symbols),
        'whole_month_suspended_without_trade_codes': int((~code_flags.trade_seen & code_flags.suspension_days.eq(len(june))).sum()),
        'identity_warning_rows': int(universe.identity_warning.sum()), 'identity_alerts': IDENTITY_ALERTS,
        'status_after_delisting_rows': int(status.outside_confirmed_lifecycle.sum()),
        'delisting_evidence': 'https://static.cninfo.com.cn/finalpage/2023-07-12/1217273034.PDF',
        'mom_20_valid': int(mart.mom_20.notna().sum()),
        'label_status_counts': {str(h): mart['label_status_' + str(h)].value_counts().astype(int).to_dict() for h in (5, 20)},
        'return_version_checks': comparisons,
        'scope': 'seven_symbols_prices_may_july_2023_june_historical_candidate_pool',
        'limitations': ['candidate_universe_not_exhaustive', 'historical_code_backfill',
            'no_absolute_server_batch_or_row_limit', 'quota_and_rate_limit_unknown',
            'no_full_market_prices_or_execution_backtest', 'field_unit_samples_do_not_prove_global_accuracy'],
        'structural_pass': not (bool(conflicts.any()) or bool(unknown_enums.any()) or bool(universe.membership_overlap.any())),
        'inputs': provenance}
    return tables, {'dataset': mart}, report


def june_market_plan(universe, report):
    """使用真实逐日历史分母，七代码只是已验证粒度，不是服务端上限。"""
    if set(universe.trade_date.dt.strftime('%Y%m')) != {'202306'}:
        raise ValueError('整月计划只接受六月历史分母')
    reusable = set(report.get('june_cached_symbols', []))
    remaining = universe.loc[~universe.stock_code.isin(reusable)]
    tasks = []
    for method in ('get_stock_daily', 'get_stock_daily_post'):
        tasks.extend(monthly_quote_tasks(remaining, None, batch_size=7, start='2023-06-01', end='2023-06-30', method=method))
    symbols = sorted(set(universe.stock_code))
    status_calls = 2 * math.ceil(len(set(remaining.stock_code)) / 7)
    profiles = report['input_profiles']
    per_row = {}
    for method in ('get_stock_daily', 'get_stock_daily_post'):
        items = [r for r in profiles if r['method'] == method and r['symbols'] == 7]
        per_row[method] = sum(i['raw_bytes'] for i in items) / sum(i['rows'] for i in items)
    price_raw = len(universe) * sum(per_row.values())
    status_profiles = [r for r in profiles if r['method'] in ('get_suspended_list', 'get_st_list') and r['symbols'] == 7]
    status_per_row = sum(r['raw_bytes'] for r in status_profiles) / sum(r['rows'] for r in status_profiles)
    # 状态接口在摘牌后也可能补false，因此响应/存储上界先按代码×日历估算。
    status_rows = 2 * len(symbols) * universe.trade_date.nunique()
    expected_raw = price_raw + status_per_row * status_rows
    return {'execution_authorized': False, 'full_market_price_requests_executed': 0, 'period': '2023-06',
        'market_group': 'SH_SZ_A', 'stock_count': len(symbols), 'sessions': int(universe.trade_date.nunique()),
        'expected_security_days': len(universe), 'identity_quarantined_codes': sorted(set(universe.loc[universe.identity_warning, 'stock_code'])),
        'reused_symbols': sorted(reusable), 'new_request_symbol_count': int(remaining.stock_code.nunique()),
        'new_price_security_days': len(remaining),
        'batch_size_verified': 7, 'batch_size_is_server_maximum': False, 'price_calls': len(tasks),
        'status_calls': status_calls, 'discovery_calls_remaining': 0,
        'new_business_calls_before_cache_reuse': 4 * math.ceil(len(symbols) / 7),
        'new_business_calls_after_cache_reuse': len(tasks) + status_calls,
        'raw_price_bytes_estimate': round(price_raw), 'measured_raw_bytes_per_row': per_row,
        'raw_status_rows_estimate': int(status_rows), 'raw_status_bytes_estimate': round(status_per_row * status_rows),
        'measured_status_raw_bytes_per_row': status_per_row,
        'raw_total_bytes_estimate': round(expected_raw),
        'single_version_total_disk_mib_scenario': [40, 100], 'recommended_free_space_gib': 1,
        'disk_scope': '40_to_100_MiB_planning_scenario_includes_metadata_core_mart_overhead_not_backups_or_unbounded_revisions',
        'symbols': symbols, 'price_tasks': tasks,
        'status_request_rule': 'each_7_historical_union_symbols_x_June_x_explicit_suspended_and_st_without_boolean_filter',
        'limitations': report['limitations'], 'research_ready': False}
