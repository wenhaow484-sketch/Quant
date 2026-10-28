"""显式读取本地 PandaData 缓存；无供应商 SDK 导入、网络和主库写入。"""
import json
import re

import duckdb
import numpy as np
import pandas as pd

from .config import within_root
from .lake import Lake, sha256
from .research_dataset import (build_research_dataset, build_universe, compare_return_versions,
                               is_shsz_ashare, resolve_observations)

SAMPLE_SYMBOLS = ['000001.SZ', '002411.SZ']


def read_cached_inputs(settings, legacy_run=None):
    result = []
    reader = object.__new__(Lake)
    reader.settings = settings
    for relative in ('catalog.duckdb', 'state/interface_audit.duckdb'):
        path = within_root(settings.warehouse, relative)
        if not path.is_file():
            continue
        with duckdb.connect(str(path), read_only=True) as con:
            records = con.execute('SELECT * FROM raw_batches ORDER BY fetched_at,batch_id').fetchall()
        for row in records:
            record = reader._record(row)
            frame, meta = reader.read_raw(record)
            result.append((frame, meta | {'evidence_id': meta['batch_id'], 'evidence_hash': record['manifest_sha256']}))
    if legacy_run:
        if not re.fullmatch(r'\d{8}_\d{6}_\d{6}', legacy_run):
            raise ValueError('非法缓存运行标识')
        root = within_root(settings.data_root, 'reports/pandadata/' + legacy_run)
        manifest = root / 'audit_manifest.json'
        data = json.loads(manifest.read_text(encoding='utf-8'))
        for call in data['calls']:
            name = call.get('id', '')
            allowed = name in ('calendar_2023', 'daily_000001.SZ_2023', 'daily_002411.SZ_2023') or name.startswith('historical_pool_')
            if not allowed or call.get('status') != 'PASS':
                continue
            relative = 'raw/' + name + '.json'
            path = within_root(root, relative)
            digest = sha256(path)
            if digest != data['files'][relative]:
                raise ValueError('历史缓存哈希不一致')
            saved = json.loads(path.read_text(encoding='utf-8'))
            if saved['call']['method'] != call['method'] or saved['call']['params'] != call['params']:
                raise ValueError('历史调用清单不一致')
            frame = pd.DataFrame(**saved['frame'])
            meta = {'method': call['method'], 'params': call['params'], 'evidence_id': 'legacy:' + name + ':' + digest,
                    'evidence_hash': digest, 'legacy_manifest_sha256': sha256(manifest),
                    'fetched_at': saved['call']['recorded_at']}
            result.append((frame, meta))
    return result


def _observations(frame, meta, fields):
    required = ['symbol', 'date'] + fields
    if frame.empty:
        return pd.DataFrame(columns=['stock_code', 'trade_date'] + fields + ['evidence_id', 'observed_at'])
    if not set(required).issubset(frame):
        raise ValueError('缓存缺少契约字段')
    out = frame[required].rename(columns={'symbol': 'stock_code', 'date': 'trade_date'}).copy()
    text = out.trade_date.astype(str)
    if not text.str.fullmatch(r'(?:\d{8}|\d{4}-\d{2}-\d{2})').all():
        raise ValueError('缓存日期格式异常')
    out['trade_date'] = pd.to_datetime(text, format='mixed', errors='raise')
    params = meta.get('params', {})
    symbols = params.get('symbol')
    symbols = [symbols] if isinstance(symbols, str) else symbols
    if symbols and not out.stock_code.isin(symbols).all():
        raise ValueError('响应含请求外证券')
    if params.get('start_date') and out.trade_date.lt(pd.Timestamp(params['start_date'])).any():
        raise ValueError('响应早于请求范围')
    if params.get('end_date') and out.trade_date.gt(pd.Timestamp(params['end_date'])).any():
        raise ValueError('响应晚于请求范围')
    if params.get('date'):
        requested = params['date']
        requested = [requested] if isinstance(requested, str) else requested
        if not out.trade_date.isin(pd.to_datetime(requested, format='mixed')).all():
            raise ValueError('名单响应日期越界')
    if not out.stock_code.map(is_shsz_ashare).all():
        out = out.loc[out.stock_code.map(is_shsz_ashare)].copy()
    out['evidence_id'], out['observed_at'] = meta['evidence_id'], meta['fetched_at']
    return out


def calendar_from_cache(records, *, required_range=None):
    """沪深研究只使用SH市场日历；全自然日请求必须完整，避免压缩收益窗口。"""
    observations = []
    covered = set()
    for frame, meta in records:
        params = meta.get('params', {})
        if params.get('exchange', 'SH') != 'SH':
            raise ValueError('沪深研究不能混用其他市场日历')
        if not {'nature_date', 'is_trade'}.issubset(frame):
            raise ValueError('日历缺少契约字段')
        if 'exchange' in frame and (frame.exchange.notna() & frame.exchange.ne('SH')).any():
            raise ValueError('日历响应交易所与请求不符')
        text = frame.nature_date.astype(str)
        if not text.str.fullmatch(r'(?:\d{8}|\d{4}-\d{2}-\d{2})').all():
            raise ValueError('日历日期格式异常')
        days = pd.to_datetime(text, format='mixed', errors='raise')
        if days.isna().any():
            raise ValueError('日历日期为空')
        flags = frame.is_trade.astype(str)
        if not flags.isin(['0', '1']).all():
            raise ValueError('日历枚举未知')
        start, end = params.get('start_date'), params.get('end_date')
        if (start and days.lt(pd.Timestamp(start)).any()) or (end and days.gt(pd.Timestamp(end)).any()):
            raise ValueError('日历响应越出请求范围')
        selected = params.get('is_trading_day')
        if selected is not None:
            if str(selected) not in ('0', '1') or not flags.eq(str(selected)).all():
                raise ValueError('日历响应与交易日筛选不符')
        elif start and end:
            expected = set(pd.date_range(start, end, freq='D'))
            if not expected or set(days) != expected:
                raise ValueError('日历请求缺少自然日，不能据此计算交易窗口')
            covered.update(expected)
        observations.append(pd.DataFrame({'trade_date': days,
            'is_trade': flags.eq('1'), 'evidence_id': meta['evidence_id'],
            'observed_at': pd.to_datetime(meta['fetched_at'], utc=True)}))
    if not observations:
        raise ValueError('缺少日历')
    if required_range is not None:
        required = set(pd.date_range(*required_range, freq='D'))
        if not required or not required.issubset(covered):
            raise ValueError('日历未证明覆盖所需完整自然日范围')
    combined = pd.concat(observations, ignore_index=True).drop_duplicates()
    if combined.duplicated(['trade_date', 'evidence_id']).any():
        raise ValueError('同批次日历冲突')
    chosen = combined.sort_values(['observed_at', 'evidence_id']).drop_duplicates('trade_date', keep='last')
    return pd.DatetimeIndex(chosen.loc[chosen.is_trade, 'trade_date'].sort_values())


def build_cached_research(settings, legacy_run=None):
    inputs = read_cached_inputs(settings, legacy_run)
    buckets = {name: [] for name in ('trade', 'suspended', 'st', 'post', 'plain')}
    calendars, coverage = [], {}
    versions, provenance, input_sizes, excluded = [], [], [], []
    fields = {'get_trade_list': ('trade', []), 'get_suspended_list': ('suspended', ['is_suspended']),
              'get_st_list': ('st', ['is_st']), 'get_stock_daily_post': ('post', ['close']),
              'get_stock_daily': ('plain', ['open', 'close', 'volume', 'amount', 'limit_up', 'limit_down'])}
    for frame, meta in inputs:
        method = meta['method']
        if method not in fields and method != 'get_trade_cal':
            continue
        provenance.append({'method': method, 'evidence_id': meta['evidence_id'], 'sha256': meta['evidence_hash']})
        input_sizes.append({'method': method, 'rows': len(frame)})
        if method == 'get_trade_cal':
            calendars.append((frame, meta))
            continue
        name, columns = fields[method]
        if not frame.empty and 'symbol' in frame:
            rejected = frame.loc[~frame.symbol.map(is_shsz_ashare), 'symbol']
            if len(rejected):
                excluded.append({'evidence_id': meta['evidence_id'], 'rows': len(rejected), 'codes': sorted(set(rejected))})
        obs = _observations(frame, meta, columns)
        buckets[name].append(obs)
        if name == 'post' and len(obs):
            versions.append((obs, meta))
        if name == 'trade' or (name == 'suspended' and not meta['params'].get('symbol')):
            for day in obs.trade_date.unique():
                key = pd.Timestamp(day)
                coverage.setdefault(key, {'trade_date': key, 'trade_market_response': False, 'suspended_market_response': False})
                coverage[key]['trade_market_response' if name == 'trade' else 'suspended_market_response'] = True
    if any(not values for values in buckets.values()) or not calendars:
        raise ValueError('缺少必要缓存：请显式指定既有 PandaData 审计运行，不能自动联网补齐')
    frames = {k: pd.concat(v, ignore_index=True) for k, v in buckets.items()}
    cov = pd.DataFrame(list(coverage.values())).sort_values('trade_date').reset_index(drop=True)
    identity_alerts = [{'stock_code': '302132.SZ', 'previous_code': '300114.SZ', 'effective_date': '2025-02-17',
                       'source': 'https://www.cnindex.com.cn/zh_information/notices_news/2025/202502/P020250212310734081331.pdf'}]
    universe = build_universe(frames['trade'], frames['suspended'], frames['st'], cov, identity_alerts=identity_alerts)
    calendar = calendar_from_cache(calendars)
    dataset = build_research_dataset(frames['post'], frames['plain'], frames['suspended'], frames['st'], universe, calendar,
        symbols=SAMPLE_SYMBOLS, start='2023-03-01', end='2023-07-12', data_cutoff='2023-07-12',
        delistings={'002411.SZ': '2023-07-12'})
    latest = max((v for v in versions if v[1]['params'].get('symbol') == '000001.SZ' and str(v[1]['params'].get('end_date')).replace('-', '') == '20230712'),
                 key=lambda v: v[1]['fetched_at'], default=None)
    comparisons = []
    if latest:
        for prior, meta in versions:
            if meta['evidence_id'] == latest[1]['evidence_id'] or not prior.stock_code.eq('000001.SZ').any():
                continue
            comparisons.append({'earlier': meta['evidence_id'], 'later': latest[1]['evidence_id'],
                                'earlier_observed_at': meta['fetched_at'], 'later_observed_at': latest[1]['fetched_at'],
                                'results': compare_return_versions(prior, latest[0], calendar)})
    plain = resolve_observations(frames['plain'], ['open', 'close', 'volume', 'amount', 'limit_up', 'limit_down'])
    sample_plain = plain.loc[plain.trade_date.between('2023-03-01', '2023-07-12') & plain.stock_code.isin(SAMPLE_SYMBOLS)]
    ratio = pd.to_numeric(sample_plain.amount) / pd.to_numeric(sample_plain.volume)
    metrics = {'median_amount_per_native_volume_to_close': float((ratio / pd.to_numeric(sample_plain.close)).replace([np.inf, -np.inf], np.nan).median()),
               'units_verified': False, 'meaning': 'relative_consistency_only'}
    labels = {str(h): dataset['label_status_' + str(h)].value_counts().astype(int).to_dict() for h in (5, 20)}
    report = {'policy_version': 'shsz-research-v1', 'market_group': 'SH_SZ_A', 'research_ready': False,
              'symbols': SAMPLE_SYMBOLS, 'dataset_rows': len(dataset), 'universe_rows': len(universe),
              'calendar_sessions': len(dataset.trade_date.unique()), 'coverage': cov.astype({'trade_date': str}).to_dict('records'),
              'finite_mom_20': int(dataset.mom_20.notna().sum()), 'finite_label_20': int(dataset.label_20.notna().sum()),
              'label_status_counts': labels, 'suspended_rows': int(dataset.is_suspended.eq(True).sum()),
              'st_rows': int(dataset.is_st.eq(True).sum()), 'return_comparisons': comparisons, 'ordinary_unit_diagnostics': metrics,
              'input_profiles': input_sizes, 'scope_exclusions': excluded, 'inputs': provenance,
              'identity_alerts': identity_alerts, 'identity_warning_rows': int(universe.identity_warning.sum()),
              'delisting_evidence': {'code': '002411.SZ', 'effective_date': '2023-07-12',
                   'source': 'https://static.cninfo.com.cn/finalpage/2023-07-12/1217273034.PDF'},
              'limitations': ['fixed_sample_selection_not_full_market', 'sparse_historical_membership',
                             'no_20_session_return_comparison_between_download_vintages', 'ordinary_units_unknown', 'historical_code_backfill',
                             'no_execution_backtest_or_model_training']}
    return {'universe': universe, 'dataset': dataset, 'coverage': cov}, report
