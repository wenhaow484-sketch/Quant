"""显式列名矩阵和原基线候选规则；新特征缺失不能改变预测分母。"""
import numpy as np
import pandas as pd

from .experiment_plan import BASE_FEATURES, EXTRA_FEATURES
from .ml_experiment import classify

KEYS = ['stock_code','trade_date','security_id']


def attach_features(frame, extra):
    columns = [*KEYS,*EXTRA_FEATURES,*[n+'_status' for n in EXTRA_FEATURES],'feature_available_at']
    addition = extra[columns].rename(columns={'feature_available_at':'extra_available_at'})
    merged = frame.merge(addition,on=KEYS,how='left',sort=False,validate='one_to_one',indicator=True)
    if len(merged) != len(frame) or not merged.pop('_merge').eq('both').all():
        raise ValueError('特征未完整覆盖原候选键，不能静默缩小样本')
    if not merged[KEYS].reset_index(drop=True).equals(frame[KEYS].reset_index(drop=True)):
        raise ValueError('特征连接改变原训练行序')
    available = merged[list(EXTRA_FEATURES)].notna().any(axis=1)
    if (available & ~merged.extra_available_at.lt(merged.earliest_decision_at)).any():
        raise ValueError('新特征尚不可用于该计划入场时点')
    for name in EXTRA_FEATURES:
        if not merged[name].notna().eq(merged[name+'_status'].eq('valid')).all():
            raise ValueError('新特征值与缺失原因矛盾')
    return merged


def classify_samples(frame, plan):
    in_scope = frame.trade_date.between(pd.Timestamp(plan.dates['signal_start']),pd.Timestamp(plan.dates['signal_end']))
    frame = frame.loc[in_scope].copy()
    stage, score, observed, reason = classify(frame,plan.boundaries)
    if (score & ~np.isfinite(frame[list(BASE_FEATURES)].to_numpy(dtype=float)).all(axis=1)).any():
        raise ValueError('原基础候选声称有效但三动量非有限')
    frame['stage'] = stage.replace({'test':'diagnostic'})
    frame['scorable'],frame['observed'],frame['sample_reason'] = score,observed,reason
    return frame


def named_matrix(frame, model_spec, target=None):
    names = list(model_spec.feature_names)
    if any(c not in frame for c in names) or target is not None and target not in frame:
        raise ValueError('显式特征或目标列缺失')
    matrix = frame[names].to_numpy(dtype=np.float32)
    if np.isinf(matrix).any() or not np.isfinite(frame[list(BASE_FEATURES)].to_numpy(dtype=np.float32)).all():
        raise ValueError('基础特征不能缺失；扩展特征只接受有限值或NaN')
    labels = None if target is None else frame[target].to_numpy(dtype=np.float32)
    if labels is not None and not np.isfinite(labels).all():
        raise ValueError('监督标签含无效值')
    return matrix,labels
