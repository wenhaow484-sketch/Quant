"""参考数据的用途级验收；不把最新观测时间伪装成历史可得时间。"""
import json

import duckdb
import numpy as np
import pandas as pd

from .codec import decode_frame
from .replay_inputs import FrozenReader


def read_raw(reader, record):
    meta = reader.json(dict(path=record['manifest_path'], sha256=record['manifest_sha256']))
    path = reader.file(dict(path=meta['parquet_path'], sha256=meta['parquet_sha256']))
    with duckdb.connect() as con:
        stored = con.execute('SELECT * FROM read_parquet(?, hive_partitioning=false)', [str(path)]).df()
    from .lake import verify_raw_payload
    verify_raw_payload(stored, meta['frame'])
    return decode_frame(stored, meta['frame']), meta


def check_keys(frame, keys):
    if not set(keys).issubset(frame) or frame[keys].isna().any().any() or frame.duplicated(keys).any():
        raise ValueError('参考数据业务键缺失或重复')


def dates(series):
    result = pd.to_datetime(series.astype(str), format='%Y%m%d', errors='raise')
    if result.isna().any():
        raise ValueError('日期不能为空')
    return result


def equal_split(full, parts, keys):
    check_keys(full, keys)
    joined = pd.concat(parts, ignore_index=True)
    check_keys(joined, keys)
    a, b = [f.sort_values(keys).reset_index(drop=True) for f in (full, joined)]
    pd.testing.assert_frame_equal(a, b, check_dtype=False, check_exact=True)
    return dict(status='PASS', rows=len(a), comparison='exact_full_vs_disjoint_union')


def index_prices(raw, symbols, calendar, start, end):
    check_keys(raw, ['symbol', 'date'])
    out = raw.rename(columns={'symbol': 'index_code'}).copy()
    out['trade_date'] = dates(out.pop('date'))
    wanted = calendar[(calendar >= pd.Timestamp(start)) & (calendar <= pd.Timestamp(end))]
    expected = pd.MultiIndex.from_product([symbols, wanted], names=['index_code', 'trade_date'])
    actual = pd.MultiIndex.from_frame(out[['index_code', 'trade_date']])
    if len(expected.difference(actual)) or len(actual.difference(expected)):
        raise ValueError('指数与完整市场日历不一致，不能发布')
    for column in ('open', 'close', 'high', 'low', 'pre_close'):
        out[column] = pd.to_numeric(out[column], errors='raise')
        if not (np.isfinite(out[column]) & out[column].gt(0)).all():
            raise ValueError('指数点位缺失、非有限或非正')
    if (out.high < out[['open', 'close', 'low']].max(axis=1)).any() or (out.low > out[['open', 'close']].min(axis=1)).any():
        raise ValueError('指数OHLC关系异常')
    # 成交量额的单位没有在本任务独立核验，不将它们引入标准化点位表。
    out = out[['index_code', 'trade_date', 'open', 'close', 'high', 'low', 'pre_close']]
    out['return_type'] = 'price_index_no_dividend_reinvestment'
    out['available_at'] = pd.NaT
    return out


def left_join_preserving(base, reference, keys):
    check_keys(base, keys)
    check_keys(reference, keys)
    out = base.merge(reference, on=keys, how='left', validate='one_to_one', sort=False)
    if len(out) != len(base) or not out[keys].equals(base[keys].reset_index(drop=True)):
        raise ValueError('连接改变原候选分母或键顺序')
    return out


def share_capital(raw, anchor, prices):
    """同日未复权价格×股数；未知不前填。全股本按A股报价估值只是明确代理口径。"""
    keys = ['stock_code', 'trade_date']
    check_keys(raw, ['symbol', 'date'])
    f = raw.rename(columns={'symbol': 'stock_code'}).copy()
    f['trade_date'] = dates(f.pop('date'))
    fields = {'total': 'total_shares', 'total_a': 'total_a_shares',
        'circulation_a': 'circulating_a_shares', 'free_circulation': 'free_float_shares',
        'non_circulation_a': 'non_circulating_a_shares', 'preferred_shares': 'preferred_shares'}
    f = f.rename(columns=fields)
    for col in fields.values():
        f[col] = pd.to_numeric(f[col], errors='raise')
    merged = left_join_preserving(anchor, f[keys + list(fields.values())], keys)
    merged = left_join_preserving(merged, prices[keys + ['close']], keys)
    has = merged.total_shares.notna()
    good = has.copy()
    for col in fields.values():
        good &= np.isfinite(merged[col]) & merged[col].ge(0)
    good &= (merged.total_shares.ge(merged.total_a_shares) & merged.total_a_shares.gt(0)
        & merged.total_a_shares.ge(merged.circulating_a_shares)
        & merged.circulating_a_shares.ge(merged.free_float_shares)
        & np.isclose(merged.total_a_shares, merged.circulating_a_shares + merged.non_circulating_a_shares, atol=1, rtol=0))
    price_ok = np.isfinite(merged.close) & merged.close.gt(0)
    merged['missing_reason'] = np.where(~has, 'share_key_absent', np.where(~good, 'invalid_share_structure',
        np.where(~price_ok, 'missing_or_invalid_unadjusted_close', None)))
    valid = good & price_ok
    for output, column in {'total_cap_a_quote_cny': 'total_shares',
                          'a_share_cap_cny': 'total_a_shares',
                          'circulating_a_cap_cny': 'circulating_a_shares',
                          'free_float_cap_cny': 'free_float_shares'}.items():
        merged[output] = (merged.close * merged[column]).where(valid)
    # 有H/B/优先股时，不把A股价格乘所有类别股数称为真实公司总市值。
    merged['mixed_share_classes'] = (merged.total_shares.ne(merged.total_a_shares) | merged.preferred_shares.gt(0)).where(has)
    merged['available_at'] = pd.NaT
    merged['pit_verified'] = False
    return merged


def historical_industry_for_use(frame, *, purpose, evidence):
    if purpose not in ('current_description', 'historical_exposure', 'historical_feature'):
        raise ValueError('未知行业用途')
    if purpose != 'current_description' and not evidence.get('historical_intervals_verified'):
        raise ValueError('历史行业有效区间/版本尚未验收')
    if purpose == 'historical_feature' and not evidence.get('available_at_verified'):
        raise ValueError('历史行业可得时间未经核验')
    if purpose != 'current_description':
        check_keys(frame, ['security_id', 'reference', 'level', 'in_date'])
        if 'out_date' not in frame:
            raise ValueError('缺少行业退出边界')
        for _, group in frame.groupby(['security_id', 'reference', 'level']):
            group = group.sort_values('in_date')
            starts = pd.to_datetime(group.in_date).tolist()
            ends = pd.to_datetime(group.out_date).tolist()
            for i, (start, end) in enumerate(zip(starts, ends)):
                if pd.notna(end) and end <= start:
                    raise ValueError('行业区间须为[start,end)')
                if i+1 < len(starts) and (pd.isna(end) or starts[i+1] < end):
                    raise ValueError('行业区间重叠或开放区间后仍有版本')
    return frame.copy()


def financial_versions_asof(frame, cutoff, *, semantics_verified=False):
    if not semantics_verified:
        raise ValueError('公告与修订时间语义未核验，禁止构造历史财务特征')
    required = ['security_id', 'report_period', 'statement_scope', 'version_id', 'announced_at', 'available_at']
    if not set(required).issubset(frame) or frame[required].isna().any().any():
        raise ValueError('缺少报告期/报表口径/修订/可得时间')
    valid = frame[(pd.to_datetime(frame.available_at) <= pd.Timestamp(cutoff)) &
                  (pd.to_datetime(frame.announced_at) <= pd.Timestamp(cutoff))]
    return valid.sort_values(['available_at', 'version_id']).drop_duplicates(
        ['security_id', 'report_period', 'statement_scope'], keep='last')
