"""沪深候选股票池与收益研究；纯计算，不联网、不训练、不推断缺失状态。"""
import re

import numpy as np
import pandas as pd

KEY = ['stock_code', 'trade_date']
POLICY_VERSION = 'shsz-research-v1'
FEATURE_COLUMNS = ['mom_5', 'mom_10', 'mom_20', 'volume_ratio_5_20', 'amount_ratio_5_20', 'turnover_ratio']


def is_shsz_ashare(code):
    # 仅纳入已识别的普通 A 股代码段；B股、基金、指数、北交所和未知新段另记覆盖限制。
    if not isinstance(code, str) or not re.fullmatch(r'\d{6}\.(?:SH|SZ)', code):
        return False
    number = int(code[:6])
    if code.endswith('.SZ'):
        return (1 <= number <= 4999 and not 1001 <= number <= 1199) or 300000 <= number <= 309799
    return bool(re.fullmatch(r'(?:600|601|603|605|688)\d{3}\.SH', code))


def resolve_observations(frame, values):
    """同批次冲突拒绝；跨批次采用最新观察，原修订及完整来源在 Raw 保留。"""
    needed = KEY + list(values) + ['evidence_id', 'observed_at']
    if not set(needed).issubset(frame.columns):
        raise ValueError('观察缺少契约列')
    out = frame[needed].copy()
    out['trade_date'] = pd.to_datetime(out.trade_date, errors='raise').dt.normalize()
    out['observed_at'] = pd.to_datetime(out.observed_at, utc=True, errors='raise')
    if out[KEY + ['evidence_id', 'observed_at']].isna().any().any():
        raise ValueError('空业务键或来源')
    out = out.drop_duplicates()
    if out.duplicated(KEY + ['evidence_id']).any():
        raise ValueError('同批次业务键冲突')
    return out.sort_values(['observed_at', 'evidence_id']).drop_duplicates(KEY, keep='last').reset_index(drop=True)


def build_universe(trade, suspended, st, coverage, identity_alerts=None):
    t = resolve_observations(trade, [])
    s = resolve_observations(suspended, ['is_suspended'])
    risk = resolve_observations(st, ['is_st'])
    for frame, col in ((s, 'is_suspended'), (risk, 'is_st')):
        if not frame[col].map(lambda x: isinstance(x, (bool, np.bool_))).all():
            raise ValueError('状态必须为显式布尔')
    t, s, risk = [f.loc[f.stock_code.map(is_shsz_ashare)].copy() for f in (t, s, risk)]
    keys = pd.concat([t[KEY], s.loc[s.is_suspended, KEY]], ignore_index=True).drop_duplicates()
    t = t.rename(columns={'evidence_id': 'trade_evidence_id', 'observed_at': 'trade_observed_at'})
    s = s.rename(columns={'evidence_id': 'suspension_evidence_id', 'observed_at': 'suspension_observed_at'})
    risk = risk.rename(columns={'evidence_id': 'st_evidence_id', 'observed_at': 'st_observed_at'})
    out = keys.merge(t, on=KEY, how='left', validate='one_to_one').merge(s, on=KEY, how='left', validate='one_to_one')
    out = out.merge(risk, on=KEY, how='left', validate='one_to_one')
    out['in_trade_list'] = out.trade_evidence_id.notna()
    out['is_suspended'] = out.is_suspended.astype('boolean')
    out['is_st'] = out.is_st.astype('boolean')
    out['in_suspended_list'] = out.is_suspended.eq(True).fillna(False)
    out['membership_overlap'] = out.in_trade_list & out.in_suspended_list
    out['entry_candidate'] = (out.in_trade_list & ~out.in_suspended_list & ~out.membership_overlap).astype('boolean')
    out['listed_candidate'] = True
    out['keep_existing_position'] = True
    cov = coverage.copy()
    cov['trade_date'] = pd.to_datetime(cov.trade_date).dt.normalize()
    if cov.duplicated('trade_date').any():
        raise ValueError('覆盖表日期重复')
    out = out.merge(cov, on='trade_date', how='left', validate='many_to_one')
    for col in ('trade_market_response', 'suspended_market_response'):
        out[col] = out[col].astype('boolean').fillna(False)
    out['market_group'] = 'SH_SZ_A'
    out['market_completeness_verified'] = False
    out['policy_version'] = POLICY_VERSION
    out['identity_warning'] = False
    for alert in identity_alerts or []:
        affected = out.stock_code.eq(alert['stock_code']) & out.trade_date.lt(pd.Timestamp(alert['effective_date']))
        out.loc[affected, 'identity_warning'] = True
        out.loc[affected, 'entry_candidate'] = False
    return out.sort_values(KEY).reset_index(drop=True)


def _calendar(calendar):
    dates = pd.DatetimeIndex(pd.to_datetime(calendar)).normalize()
    if dates.has_duplicates or dates.hasnans or not dates.is_monotonic_increasing:
        raise ValueError('交易日历必须唯一且递增')
    return dates


def market_returns(prices, calendar, horizon, forward=False):
    """按市场交易日，而非该股票最近 N 根非缺失 bar；不前向填价。"""
    dates = _calendar(calendar)
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon <= 0:
        raise ValueError('非法收益窗口')
    series = pd.Series(prices).reindex(dates).astype(float)
    valid = series.gt(0) & np.isfinite(series)
    full = valid.astype(int).rolling(horizon + 1, min_periods=horizon + 1).sum().eq(horizon + 1)
    past = series.div(series.shift(horizon)).sub(1).where(full)
    return past.shift(-horizon) if forward else past


def compare_return_versions(earlier, later, calendar, horizons=(5, 20), tolerance=1e-7):
    """区分价格重标度与区间收益改变；没有足够共同窗口时绝不报告通过。"""
    records = []
    for code in sorted(set(earlier.stock_code) & set(later.stock_code)):
        a = earlier.loc[earlier.stock_code.eq(code)].set_index('trade_date').close
        b = later.loc[later.stock_code.eq(code)].set_index('trade_date').close
        if a.index.has_duplicates or b.index.has_duplicates:
            raise ValueError('版本比较业务键重复')
        for h in horizons:
            for forward in (False, True):
                x, y = market_returns(a, calendar, h, forward), market_returns(b, calendar, h, forward)
                valid = x.notna() & y.notna()
                error = float((x[valid] - y[valid]).abs().max()) if valid.any() else None
                records.append({'stock_code': code, 'horizon': h, 'direction': 'future' if forward else 'past',
                                'pairs': int(valid.sum()), 'max_abs_return_diff': error,
                                'status': 'INSUFFICIENT' if error is None else ('PASS' if error <= tolerance else 'CHANGED')})
    return records


def build_research_dataset(post, plain, suspended, st, universe, calendar, *, symbols, start, end,
                           data_cutoff, delistings=None, unit_contract=None):
    dates = _calendar(calendar)
    if pd.Timestamp(start) > pd.Timestamp(end) or pd.Timestamp(end) > pd.Timestamp(data_cutoff):
        raise ValueError('样本范围必须位于数据截止日之内')
    if not symbols or len(set(symbols)) != len(symbols) or not all(map(is_shsz_ashare, symbols)):
        raise ValueError('仅接受唯一的沪深 A 股样本')
    p = resolve_observations(post, ['close']).rename(columns={'close': 'close_post', 'evidence_id': 'post_evidence_id', 'observed_at': 'post_observed_at'})
    p = p.loc[p.trade_date.le(pd.Timestamp(data_cutoff))]
    fields = ['open', 'close', 'volume', 'amount', 'limit_up', 'limit_down']
    q = resolve_observations(plain, fields).rename(columns={c: c + '_native' for c in fields} | {'evidence_id': 'plain_evidence_id', 'observed_at': 'plain_observed_at'})
    s = resolve_observations(suspended, ['is_suspended'])
    r = resolve_observations(st, ['is_st'])
    s = s.rename(columns={'evidence_id': 'suspension_evidence_id', 'observed_at': 'suspension_observed_at'})
    r = r.rename(columns={'evidence_id': 'st_evidence_id', 'observed_at': 'st_observed_at'})
    full = pd.MultiIndex.from_product([symbols, dates], names=KEY).to_frame(index=False)
    for frame in (p, q, s, r):
        full = full.merge(frame, on=KEY, how='left', validate='one_to_one')
    member = universe[KEY + ['entry_candidate', 'trade_evidence_id', 'listed_candidate']]
    full = full.merge(member, on=KEY, how='left', validate='one_to_one').sort_values(KEY).reset_index(drop=True)
    for col in ('is_suspended', 'is_st', 'entry_candidate', 'listed_candidate'):
        full[col] = full[col].astype('boolean')
    full.loc[full.is_suspended.eq(True).fillna(False), 'entry_candidate'] = False
    full['keep_existing_position'] = True
    full['turnover_ratio'] = np.nan  # 没有历史可得自由流通股数，不以总股本或当前股数替代。
    full['volume_shares'] = np.nan
    full['amount_cny'] = np.nan
    full['volume_ratio_5_20'] = np.nan
    full['amount_ratio_5_20'] = np.nan
    contract = unit_contract or {}
    if contract.get('verified') is True:
        if not contract.get('evidence'):
            raise ValueError('单位验收必须有证据')
        for native, standard, scale_name in [('volume_native', 'volume_shares', 'volume_shares_scale'), ('amount_native', 'amount_cny', 'amount_cny_scale')]:
            scale = contract.get(scale_name)
            if not isinstance(scale, (int, float)) or isinstance(scale, bool) or not np.isfinite(scale) or scale <= 0:
                raise ValueError('非法单位换算')
            full[standard] = pd.to_numeric(full[native], errors='coerce') * scale
            full.loc[full[standard].lt(0) | ~np.isfinite(full[standard]), standard] = np.nan
            group = full.groupby('stock_code')[standard]
            short = group.transform(lambda x: x.rolling(5, min_periods=5).mean())
            long = group.transform(lambda x: x.rolling(20, min_periods=20).mean())
            full[('volume' if native.startswith('volume') else 'amount') + '_ratio_5_20'] = short.div(long).where(long.gt(0))
    full['units_verified'] = contract.get('verified') is True
    full['decision_date'] = full.groupby('stock_code').trade_date.shift(-1)
    for h in (5, 20):
        full['label_exit_suspended_' + str(h)] = pd.Series(pd.NA, index=full.index, dtype='boolean')
    delistings = delistings or {}
    for code, index in full.groupby('stock_code').groups.items():
        series = full.loc[index].set_index('trade_date').close_post
        for h in (5, 10, 20):
            momentum = market_returns(series, dates, h)
            full.loc[index, 'mom_' + str(h)] = momentum.to_numpy()
        for h in (5, 20):
            label = market_returns(series, dates, h, forward=True)
            target = pd.Series(dates, index=dates).shift(-h)
            available = pd.Series(dates, index=dates).shift(-(h + 1))
            full.loc[index, 'label_exit_suspended_' + str(h)] = full.loc[index, 'is_suspended'].shift(-h).to_numpy()
            status = pd.Series('ok_valuation', index=dates)
            status.loc[label.isna()] = 'missing_price_window'
            status.loc[target.gt(pd.Timestamp(data_cutoff))] = 'right_censored'
            status.loc[target.isna()] = 'calendar_censored'
            if code in delistings:
                effective = pd.Timestamp(delistings[code])
                exits_after = target.ge(effective) & (target.index < effective)
                status.loc[exits_after] = 'delisted_before_horizon'
                label.loc[exits_after] = np.nan
                full.loc[index[index.map(lambda i: full.at[i, 'trade_date'] >= effective)], 'entry_candidate'] = False
            status.loc[series.isna() | series.le(0) | ~np.isfinite(series)] = 'missing_origin_price'
            full.loc[index, 'label_' + str(h)] = label.to_numpy()
            full.loc[index, 'label_end_date_' + str(h)] = target.to_numpy()
            full.loc[index, 'label_available_date_' + str(h)] = available.to_numpy()
            full.loc[index, 'label_status_' + str(h)] = status.to_numpy()
    full['label_kind'] = 'close_to_close_valuation'
    full['executable_label_verified'] = False
    full['policy_version'] = POLICY_VERSION
    full['research_ready'] = False
    return full.loc[full.trade_date.between(pd.Timestamp(start), pd.Timestamp(end))].reset_index(drop=True)


def temporal_training_mask(frame, validation_start, horizon=20):
    """拟合必须排除未实现标签；该过滤不用于选股或组合分母。"""
    boundary = pd.Timestamp(validation_start)
    return (frame.decision_date.lt(boundary) & frame['label_available_date_' + str(horizon)].lt(boundary)
            & frame['label_' + str(horizon)].notna() & frame.mom_20.notna())


def select_topk(scores, k=4):
    if type(k) is not int or k <= 0 or scores.duplicated(KEY).any():
        raise ValueError('非法组合参数或重复证券')
    required = KEY + ['score', 'entry_candidate']
    if not set(required).issubset(scores):
        raise ValueError('缺少预测或当时状态')
    eligible = scores.entry_candidate.eq(True).fillna(False) & np.isfinite(pd.to_numeric(scores.score, errors='coerce'))
    eligible &= scores.stock_code.map(is_shsz_ashare)
    out = scores.loc[eligible, required].copy()
    out['score'] = pd.to_numeric(out.score, errors='raise')
    out = out.sort_values(['trade_date', 'score', 'stock_code'], ascending=[True, False, True])
    out = out.groupby('trade_date', sort=False).head(k).copy()
    out['weight'] = 1.0 / k  # 不足四只时保留现金；不因未来标签缺失重新分配权重。
    return out.reset_index(drop=True)


def value_topk(selected, outcomes, horizon=20, decision_dates=None):
    label = 'label_' + str(horizon)
    joined = selected.merge(outcomes[KEY + [label]], on=KEY, how='left', validate='one_to_one')
    joined[label] = pd.to_numeric(joined[label], errors='coerce').where(lambda x: np.isfinite(x))
    result = []
    dates = sorted(set(selected.trade_date if decision_dates is None else decision_dates))
    for day in dates:
        group = joined.loc[joined.trade_date.eq(day)]
        missing = group[label].isna()
        result.append({'trade_date': day, 'selected_count': len(group), 'cash_weight': 1 - group.weight.sum(),
                       'missing_weight': group.loc[missing, 'weight'].sum(),
                       'research_return': np.nan if missing.any() else (group.weight * group[label]).sum(),
                       'status': 'incomplete' if missing.any() else 'valuation_only'})
    return pd.DataFrame(result)
