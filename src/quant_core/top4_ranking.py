"""冻结全预测池的精确排序；未来标签列从不参与选择。"""
import hashlib
import json

import numpy as np
import pandas as pd

NEAR_SCORE_EPSILON = 1e-8  # 只作诊断，不合并、不量化原始预测分数。


def identity_tie_key(identity, day, salt):
    # UTF-8 JSON数组，无空格，日期YYYY-MM-DD；SHA-256十六进制升序。
    payload = json.dumps([salt, pd.Timestamp(day).date().isoformat(), str(identity)],
                         ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def rank_candidates(frame, strategy, contract):
    if strategy not in ('xgb', 'reversal'):
        raise ValueError('本轮仅支持冻结 XGBoost 和反向20日动量')
    columns = ['trade_date', 'security_id', 'stock_code', 'xgb' if strategy == 'xgb' else 'mom_20']
    group = frame[columns].copy()
    if group.empty or group.trade_date.nunique() != 1 or group[['security_id', 'stock_code']].isna().any().any():
        raise ValueError('单日候选池为空、跨日或身份缺失')
    if group.security_id.duplicated().any() or group.stock_code.duplicated().any():
        raise ValueError('候选池稳定身份或有效代码重复')
    group['score'] = group.xgb if strategy == 'xgb' else -group.mom_20
    if not np.isfinite(group.score.to_numpy()).all():
        raise ValueError('候选预测含非有限值；不能按标签过滤补救')
    if contract.tie_policy == 'legacy_code':
        columns = ['score', 'stock_code']
    else:
        group['tie_key'] = [identity_tie_key(i, d, contract.tie_salt)
                            for i, d in zip(group.security_id, group.trade_date)]
        # 身份字典序是哈希碰撞的最终处理；有效代码不改变身份选择。
        columns = ['score', 'tie_key', 'security_id']
    ordered = group.sort_values(columns, ascending=[False] + [True] * (len(columns) - 1), kind='stable')
    ordered['rank'] = np.arange(1, len(ordered) + 1)
    return ordered


def tie_statistics(ordered, top_n):
    score = ordered.score
    top = score.iloc[0]
    boundary = score.iloc[min(top_n, len(score)) - 1]
    above = int(score.gt(boundary).sum())
    group_size = int(score.eq(boundary).sum())
    crosses = above < top_n < above + group_size
    return dict(trade_date=ordered.trade_date.iloc[0], candidates=len(ordered), distinct_scores=score.nunique(),
        has_any_exact_ties=score.nunique() < len(ordered), top_tie_size=int(score.eq(top).sum()),
        boundary_tie_size=group_size, boundary_tie_crosses=bool(crosses),
        boundary_slots=top_n-above if crosses else 0,
        near_boundary_count=int((score-boundary).abs().le(NEAR_SCORE_EPSILON).sum()),
        near_distinct_boundary_count=int(((score-boundary).abs().le(NEAR_SCORE_EPSILON)&score.ne(boundary)).sum()),
        near_epsilon=NEAR_SCORE_EPSILON)
