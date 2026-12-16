"""有时效的证券身份规则。公告、独立价态和派生选择都须显式固定。"""
import re
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

from .bulk_capacity import PLAIN_FIELDS, PRICE_METHODS
from .bulk_month import read_reference
from .config import within_root
from .infra.hashing import sha256
from .infra.artifacts import read_json_reference
from .post_open_core import consistent_same_bar_adjustment

POLICY = 'security-identity-intervals-v1'
CODE = re.compile(r'^(?:60|68)\d{4}\.SH$|^(?:00|30)\d{4}\.SZ$')
OFFICIAL_DOMAINS = ('sse.com.cn', 'szse.cn', 'cninfo.com.cn', 'csrc.gov.cn', 'bse.cn', 'paper.cnstock.com')


def official_evidence(settings, source):
    url = urlsplit(source['url'])
    host = url.hostname or ''
    if (url.scheme != 'https' or url.username or url.password or url.port not in (None, 443)
            or not any(host == domain or host.endswith('.' + domain) for domain in OFFICIAL_DOMAINS)
            or sha256(within_root(settings.warehouse, source['document']['path'])) != source['document']['sha256']):
        raise ValueError('证券身份官方原件或哈希不符')


def validate_intervals(intervals):
    for item in intervals:
        code, identity = item['stock_code'], item['security_id']
        start, end = (pd.Timestamp(item[key]) for key in ('start', 'end'))
        if (not CODE.fullmatch(code) or not isinstance(identity, str) or '.' in identity or ':' not in identity
                or pd.isna(start) or pd.isna(end) or start >= end
                or item['start'] != start.date().isoformat() or item['end'] != end.date().isoformat()):
            raise ValueError('证券代码、稳定ID或半开区间非法')
    for field in ('stock_code', 'security_id'):
        bounds = {}
        for item in sorted(intervals, key=lambda r: r['start']):
            key = item[field]
            if key in bounds and item['start'] < bounds[key]:
                raise ValueError(f'同一{field}有效区间重叠')
            bounds[key] = item['end']


def verify_switch_prices(frames, old, new, effective, days):
    """同日别名逐值比，不同交易日只核对前收和复权尺度。"""
    if days.has_duplicates or not days.is_monotonic_increasing or effective not in days:
        raise ValueError('生效日或市场日历不符')
    index = days.get_loc(effective)
    if index < 1:
        raise ValueError('缺少切换日前一市场日')
    prior = days[index - 1]
    overlap = None
    for method, columns in ((PRICE_METHODS[0], PLAIN_FIELDS), (PRICE_METHODS[1], ['open', 'close']),
                            ('get_st_list', ['is_st']), ('get_suspended_list', ['is_suspended'])):
        left, right = frames[method, old], frames[method, new]
        if left.index.has_duplicates or right.index.has_duplicates or prior not in left.index or effective not in right.index:
            raise ValueError('独立价态切换端点不完整')
        both = left.index.intersection(right.index)
        if overlap is not None and not both.equals(overlap):
            raise ValueError('价态重复键不一致')
        overlap = both
        x, y = left.loc[both, columns], right.loc[both, columns]
        if len(both) and (x.isna().any().any() or not x.equals(y)):
            raise ValueError('独立价态同日冲突')
        if method.startswith('get_stock_daily') and (
                not np.isfinite(left.loc[prior, columns].astype(float)).all()
                or not np.isfinite(right.loc[effective, columns].astype(float)).all()):
            raise ValueError('切换价非有限值')
        if method in ('get_st_list', 'get_suspended_list'):
            flags = pd.concat([left[columns[0]], right[columns[0]]])
            if not flags.map(lambda value: isinstance(value, (bool, np.bool_))).all():
                raise ValueError('独立状态非明确布尔值')
    plain_a, plain_b = frames[PRICE_METHODS[0], old].loc[prior], frames[PRICE_METHODS[0], new].loc[effective]
    post_a, post_b = frames[PRICE_METHODS[1], old].loc[prior], frames[PRICE_METHODS[1], new].loc[effective]
    if (plain_a.close != plain_b.pre_close or not consistent_same_bar_adjustment(
            [[post_a.open, post_a.close, post_b.open, post_b.close]],
            [[plain_a.open, plain_a.close, plain_b.open, plain_b.close]])[0]):
        raise ValueError('切换日前收或复权尺度冲突')
    return {'last_old_day': prior.date().isoformat(), 'first_new_day': effective.date().isoformat(),
            'independent_overlap_days': len(overlap)}


def load_interval_event(settings, reference):
    value = read_json_reference(settings, reference)
    if value['kind'] != POLICY or value['status'] != 'verified' or value['event_type'] != 'continuous_code_change':
        raise ValueError('仅已验证的连续变码事件允许收益映射')
    official_evidence(settings, value['official'])
    if (not value['continuity_basis'].strip() or value['security_type'] != 'ordinary_a'
            or value['same_issuer'] is not True or value['share_carryover'] is not True):
        raise ValueError('缺少同类证券和连续权益依据')
    old, new = value['intervals']
    validate_intervals([old, new])
    if (old['end'] != value['effective_date'] or new['start'] != value['effective_date']
            or old['security_id'] != new['security_id'] or old['stock_code'] == new['stock_code']
            or old['stock_code'][-2:] != new['stock_code'][-2:] or value['exchange'] != old['stock_code'][-2:]):
        raise ValueError('区间不构成同交易所连续变码')
    calendar_ref = value['calendar']
    calendar = pd.DatetimeIndex(pd.to_datetime(read_json_reference(settings, calendar_ref)['trading_dates']))
    effective = pd.Timestamp(value['effective_date'])
    codes = [old['stock_code'], new['stock_code']]
    frames, batches = {}, set()
    for probe in value['independent_raw']:
        frame, meta = read_reference(settings, probe)
        symbols = meta['params'].get('symbol')
        method = meta['method']
        if (method not in (*PRICE_METHODS, 'get_st_list', 'get_suspended_list')
                or not isinstance(symbols, list) or len(symbols) != 1 or symbols[0] not in codes
                or meta['batch_id'] in batches or (method, symbols[0]) in frames
                or not frame.symbol.eq(symbols[0]).all()):
            raise ValueError('需要两码分别独立的普通、后复权及状态证据')
        batches.add(meta['batch_id'])
        index = pd.to_datetime(frame.date.astype(str), format='mixed')
        if not index.isin(calendar).all():
            raise ValueError('独立价态日期不在交易日历内')
        frames[method, symbols[0]] = frame.set_index(index).sort_index()
    if len(frames) != 8:
        raise ValueError('独立价态证据数量不足')
    checks = verify_switch_prices(frames, *codes, effective, calendar)
    if checks != value['checks']:
        raise ValueError('独立复核结果与清单不符')
    for selection in value['source_versions']:
        read_json_reference(settings, selection)
    if not value['source_versions']:
        raise ValueError('需要明确来源版本')
    return [item | {'evidence_id': reference['sha256']} for item in (old, new)]


def within_interval(date, interval):
    return (date >= pd.Timestamp(interval['start'])) & (date < pd.Timestamp(interval['end']))


def apply_intervals(universe, intervals):
    validate_intervals(intervals)
    for item in intervals:
        code = universe.stock_code.eq(item['stock_code'])
        valid = code & within_interval(universe.trade_date, item)
        if valid.any() and (
                universe.loc[valid, 'identity_warning'].fillna(True).any()
                or not {'security_id', 'identity_resolution_id'}.issubset(universe.columns)
                or not universe.loc[valid, 'security_id'].fillna('').eq(item['security_id']).all()
                or not universe.loc[valid, 'identity_resolution_id'].fillna('').eq(item['evidence_id']).all()):
            raise ValueError('派生Core身份、隔离状态或证据哈希不符')
        universe.loc[valid, '_return_id'] = item['security_id']
        universe.loc[valid, '_return_identity_evidence'] = item['evidence_id']
    target = universe.stock_code.isin({i['stock_code'] for i in intervals})
    if (target & universe._return_identity_evidence.isna()).any():
        raise ValueError('已声明身份出现于未经核验日期，须先核查别名或代码复用')
