"""固定请求的接口调查；使用项目长期采集权限，不标准化或发布Core。"""
from contextlib import ExitStack
from dataclasses import replace
import math
from pathlib import Path
import uuid

import pandas as pd

from .config import within_root
from .lake import Lake, request_key
from .infra.artifacts import json_new, utc_now
from .infra.hashing import sha256
from .provider import PandaDataProvider, ProviderError, _compact_date


def probe_plan():
    """明确的 13 次业务请求；本计划不是全市场下载接口。"""
    plan = []
    for day in ('20220701', '20230504', '20230619', '20230711', '20230712'):
        plan.append({'id': 'suspended_' + day, 'method': 'get_suspended_list',
                     'params': {'start_date': day, 'end_date': day, 'is_suspended': True}})
    symbols = ['000001.SZ', '002411.SZ']
    plan.append({'id': 'suspended_samples', 'method': 'get_suspended_list',
                 'params': {'symbol': symbols, 'start_date': '20230504', 'end_date': '20230620'}})
    for start, end in [('20220629', '20220705'), ('20230710', '20230712')]:
        plan.append({'id': 'st_' + start, 'method': 'get_st_list',
                     'params': {'symbol': symbols, 'start_date': start, 'end_date': end}})
    for end in ('20230616', '20230620'):
        plan.append({'id': 'post_' + end, 'method': 'get_stock_daily_post',
                     'params': {'symbol': '000001.SZ', 'start_date': '20230612', 'end_date': end,
                                'st': True, 'indicator': '', 'fields': []}})
    plan.extend([
        {'id': 'post_delisted', 'method': 'get_stock_daily_post',
         'params': {'symbol': '002411.SZ', 'start_date': '20230710', 'end_date': '20230712',
                    'st': True, 'indicator': '', 'fields': []}},
        {'id': 'factors_2023', 'method': 'get_adj_factor',
         'params': {'symbol': '000001.SZ', 'start_date': '20230101', 'end_date': '20231231', 'fields': []}},
        {'id': 'daily_bj', 'method': 'get_stock_daily',
         'params': {'symbol': '835185.BJ', 'start_date': '20230710', 'end_date': '20230712',
                    'st': True, 'indicator': '', 'fields': []}},
    ])
    return plan


class PandaDataProbeProvider(PandaDataProvider):
    """复用认证和网络保护，仅接受上面逐项公开的请求。主适配器仍限两只股票。"""

    def __init__(self, settings, allow_http=True):
        super().__init__(settings, allow_http=allow_http, timeout=25)
        self._approved = {request_key(p['method'], p['params']) for p in probe_plan()}

    def _params(self, method, params):
        try:
            approved = request_key(method, params) in self._approved
        except (ValueError, TypeError):
            approved = False
        if not approved:
            raise ProviderError('request_outside_probe_plan')
        result = dict(params)
        for name in ('start_date', 'end_date'):
            if name in result:
                result[name] = _compact_date(result[name])
        if isinstance(result.get('symbol'), str):
            result['symbol'] = [result['symbol']]
        return result

    def __enter__(self):
        super().__enter__()
        try:
            root = Path(self._sdk.__file__).resolve().parent
            for name in ('readers/financial_and_factors_reader.py', 'utils/param_check_utils.py'):
                self.meta['source_hashes'][name] = sha256(root / name)
            self.meta['scope'] = 'fixed_interface_probe_v1'
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise


def probe_settings(settings):
    # 同一 Raw 格式/写锁；独立登记，主 catalog 与候选快照完全不改动。
    catalog = within_root(settings.warehouse, 'state/interface_audit.duckdb')
    return replace(settings, catalog=catalog)


def run_probe(settings, allow_http=True, provider=None):
    """幂等复用已核验 Raw；无 refresh，失败不重试，空响应作为证据保留。"""
    scoped = probe_settings(settings)
    result = {'run_id': uuid.uuid4().hex, 'started_at': utc_now(),
              'scope': 'fixed_interface_probe_v1', 'downloaded': 0, 'reused': 0,
              'calls': [], 'research_ready': False}
    with Lake(scoped) as lake, lake.writer(), ExitStack() as stack:
        active = None
        for item in probe_plan():
            method, params = item['method'], item['params']
            record = lake.cached(method, params)
            reused = record is not None
            try:
                if record is None:
                    if active is None:
                        active = stack.enter_context(provider if provider is not None else
                                                     PandaDataProbeProvider(settings, allow_http=allow_http))
                    frame = active.fetch(method, params)
                    record = lake.save_raw(method, params, frame, active.meta, active.sensitive_values)
                    result['downloaded'] += 1
                else:
                    result['reused'] += 1
                frame, meta = lake.read_raw(record)
                result['calls'].append({'id': item['id'], 'method': method, 'params': params,
                                        'status': 'EMPTY' if frame.empty else 'OK', 'rows': len(frame),
                                        'columns': list(frame.columns), 'batch_id': record['batch_id'],
                                        'reused': reused})
            except ProviderError as exc:
                result['calls'].append({'id': item['id'], 'method': method, 'params': params,
                                        'status': 'ERROR', 'category': exc.category})
                # 认证失败不在同一次调查内继续登录；已建立的会话可记录其他接口失败。
                if active is None:
                    break
    result['completed_at'] = utc_now()
    result['overall'] = 'UNVERIFIED' if not any(c['status'] == 'ERROR' for c in result['calls']) else 'INCOMPLETE'
    path = settings.reports / ('interface_probe_' + result['run_id'] + '.json')
    json_new(path, result)
    return result


def candidate_union(trade, suspended, day, status_column):
    """仅集合证据，不把缺席证券判成未上市，不由集合关系推断 ST。"""
    def selected(frame):
        if not {'symbol', 'date'}.issubset(frame.columns):
            raise ValueError('名单缺少业务键')
        if frame[['symbol', 'date']].isna().any().any():
            raise ValueError('名单含空业务键')
        if frame.duplicated(['symbol', 'date']).any():
            raise ValueError('名单存在重复业务键')
        if not frame['date'].astype(str).eq(day).all():
            raise ValueError('名单包含请求日期外的记录')
        return frame.copy()
    trade = selected(trade)
    suspended = selected(suspended)
    if status_column not in suspended:
        raise ValueError('缺少已核验的停牌字段')
    values = suspended[status_column]
    if values.isna().any() or not values.map(lambda v: type(v) is bool).all():
        raise ValueError('停牌布尔字段未验证')
    left = set(trade['symbol'])
    right = set(suspended.loc[values, 'symbol'])
    overlap = left & right
    rows = [{'stock_code': s, 'trade_date': day, 'in_trade_list': s in left,
             'in_suspended_list': s in right, 'listed_asof': None,
             'is_suspended': True if s in right else None, 'is_st': None}
            for s in sorted(left | right)]
    columns = ['stock_code', 'trade_date', 'in_trade_list', 'in_suspended_list',
               'listed_asof', 'is_suspended', 'is_st']
    return pd.DataFrame(rows, columns=columns), {'trade': len(left), 'suspended': len(right),
                                'overlap': len(overlap), 'union': len(left | right),
                                'complete': False}


def compare_daily_quotes(plain, post):
    """同代码日期逐列核验；只报告关系，不猜测单位或生成复权收益。"""
    keys = ['symbol', 'date']
    for frame in (plain, post):
        if not set(keys).issubset(frame.columns) or frame[keys].isna().any().any():
            raise ValueError('日线缺少业务键')
        if frame.duplicated(keys).any():
            raise ValueError('日线业务键重复')
    paired = post.merge(plain, on=keys, suffixes=('_post', '_plain'),
                        how='left', validate='one_to_one', indicator=True)
    matched = paired.loc[paired['_merge'].eq('both')]
    result = {'post_rows': len(post), 'matched_rows': len(matched),
              'missing_plain_rows': int(paired['_merge'].eq('left_only').sum()),
              'fields': {}, 'units_verified': False, 'pit_verified': False}
    for name in ('open', 'high', 'low', 'close', 'pre_close', 'limit_up', 'limit_down', 'volume', 'amount'):
        if name not in plain or name not in post:
            continue
        a = pd.to_numeric(matched[name + '_post'], errors='coerce')
        b = pd.to_numeric(matched[name + '_plain'], errors='coerce')
        valid = a.map(lambda v: pd.notna(v) and math.isfinite(v)) & b.map(lambda v: pd.notna(v) and math.isfinite(v))
        ratio = (a[valid & b.ne(0)] / b[valid & b.ne(0)])
        result['fields'][name] = {'comparable_rows': int(valid.sum()),
            'equal': bool(len(matched) > 0 and valid.all() and (a.sub(b).abs() <= 1e-10).all()),
            'ratio_min': float(ratio.min()) if len(ratio) else None,
            'ratio_max': float(ratio.max()) if len(ratio) else None}
    return result
