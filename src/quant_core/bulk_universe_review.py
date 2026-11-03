"""状态矩阵与冻结T∪S差异：互斥生命周期分类，UNKNOWN不伪装正常上市。"""
import pandas as pd

from .research_dataset import is_shsz_ashare

CATEGORIES = ('BEFORE_LISTING','AFTER_DELISTING','IDENTITY_CONFLICT','OUTSIDE_STRATEGY',
              'CONFIRMED_POOL_OMISSION','UNKNOWN')
KEY = ['stock_code','trade_date']


def review_status_matrices(pool, suspended, st, facts, *, period=None,allow_outside_key_differences=False):
    """facts仅取已留证官方资料；不由False、True或首末bar反推生命周期。"""
    expected = pd.MultiIndex.from_frame(pool[KEY])
    periods=set(pool.trade_date.dt.strftime('%Y-%m'))
    if len(periods)!=1 or (period is not None and periods!={period}):
        raise ValueError('状态差异审查必须对应单一历史月')
    period=next(iter(periods))
    if expected.has_duplicates:
        raise ValueError('冻结历史池存在重复键')
    normalized, summaries = {}, {}
    for name,frame,field in [('suspended',suspended,'is_suspended'),('st',st,'is_st')]:
        data = frame[['symbol','date',field]].rename(columns={'symbol':'stock_code','date':'trade_date'}).copy()
        data['trade_date'] = pd.to_datetime(data.trade_date.astype(str),format='mixed')
        if data[KEY].isna().any().any() or data.duplicated(KEY).any():
            raise ValueError('市场状态矩阵键为空或重复')
        import numpy as np
        if not data[field].map(lambda v:isinstance(v,(bool,np.bool_))).all():
            raise ValueError('市场状态不是明确真假')
        daily = data.groupby('trade_date').stock_code.agg(set)
        if set(daily.index) != set(pool.trade_date):
            raise ValueError('市场状态日期与冻结日历不符')
        codes = set(data.stock_code)
        idx = pd.MultiIndex.from_frame(data[KEY])
        extra = data.loc[~idx.isin(expected)]
        missing = expected.difference(idx)
        summaries[name] = {'rows':len(data),'unique_codes':len(codes),'sessions':len(daily),
            'daily_code_counts':{d.strftime('%Y%m%d'):len(v) for d,v in daily.items()},
            'identical_daily_code_sets':all(v==codes for v in daily),
            'rectangular_matrix':len(data)==len(codes)*len(daily) and all(v==codes for v in daily),
            'missing_frozen_keys':len(missing),'extra_keys':len(extra),'extra_codes':int(extra.stock_code.nunique()),
            'extra_true':int(extra[field].eq(True).sum()),'extra_false':int(extra[field].eq(False).sum()),
            'extra_unknown':int(extra[field].isna().sum())}
        normalized[name] = data
    merged = normalized['suspended'].merge(normalized['st'],on=KEY,how='outer',indicator=True,validate='one_to_one')
    same = bool(merged._merge.eq('both').all())
    if allow_outside_key_differences and any(v['missing_frozen_keys'] for v in summaries.values()):
        raise ValueError('市场状态缺少冻结候选键，池外差异政策不能豁免')
    if not same and not allow_outside_key_differences:
        raise ValueError('两类状态的键集合不一致，不能合并归因')
    extra = merged.loc[~pd.MultiIndex.from_frame(merged[KEY]).isin(expected)].drop(columns='_merge').copy()
    if not same:
        # 仅池外可保留单侧记录；缺席一侧仍NULL，不能由另一侧False或True补值/扩池。
        extra['is_suspended']=extra.is_suspended.astype('boolean')
        extra['is_st']=extra.is_st.astype('boolean')
        extra['state_key_match']=merged.loc[extra.index,'_merge'].astype(str)
    extra['category'] = 'UNKNOWN'
    extra['evidence_ids'] = ''
    by_code = {}
    for fact in facts:
        if not fact.get('evidence_id') or not fact.get('source_url'):
            raise ValueError('生命周期事实缺少来源证据')
        by_code.setdefault(fact['stock_code'],[]).append(fact)
    for code,index in extra.groupby('stock_code').groups.items():
        part = extra.loc[index]
        for row in part.itertuples():
            matches = []
            if not is_shsz_ashare(code):
                matches.append(('OUTSIDE_STRATEGY','strategy_scope_v1'))
            for fact in by_code.get(code,[]):
                kind = fact['kind']
                day = row.trade_date
                effective = pd.Timestamp(fact['date']) if fact.get('date') else None
                category = None
                if kind == 'listed' and day < effective:category = 'BEFORE_LISTING'
                if kind == 'delisted' and day >= effective:category = 'AFTER_DELISTING'
                if kind == 'code_retired' and day >= effective:category = 'IDENTITY_CONFLICT'
                if kind == 'code_not_yet_effective' and day < effective:category = 'IDENTITY_CONFLICT'
                if kind == 'active_interval' and pd.Timestamp(fact['start']) <= day <= pd.Timestamp(fact['end']):
                    category = 'CONFIRMED_POOL_OMISSION'
                if category:matches.append((category,fact['evidence_id']))
            # 范围外优先；明确代码变更不重复算退市；相反生命周期证据冲突保持UNKNOWN。
            categories = {c for c,_ in matches}
            if 'OUTSIDE_STRATEGY' in categories:chosen = 'OUTSIDE_STRATEGY'
            elif 'IDENTITY_CONFLICT' in categories:chosen = 'IDENTITY_CONFLICT'
            elif len(categories)==1:chosen = next(iter(categories))
            else:chosen = 'UNKNOWN'
            extra.loc[row.Index,'category'] = chosen
            extra.loc[row.Index,'evidence_ids'] = '|'.join(sorted({e for c,e in matches if c==chosen}))
    counts = {}
    for category in CATEGORIES:
        subset = extra.loc[extra.category.eq(category)]
        counts[category] = {'security_days':len(subset),'distinct_codes':int(subset.stock_code.nunique()),
            'suspended_true':int(subset.is_suspended.eq(True).sum()),'st_true':int(subset.is_st.eq(True).sum())}
    assert sum(v['security_days'] for v in counts.values()) == len(extra)
    report = {'period':period,'expected_security_days':len(pool),'historical_codes':int(pool.stock_code.nunique()),
        'matrices':summaries,'identical_state_keys':same,'categories':counts,
        'confirmed_omitted_security_days':counts['CONFIRMED_POOL_OMISSION']['security_days'],
        'unknown_security_days':counts['UNKNOWN']['security_days'],
        'matrix_hypothesis':'supported_by_observed_shape_and_verified_lifecycle_examples_not_server_implementation_proof',
        'market_completeness_verified':False,'research_ready':False,
        'classification_precedence':['OUTSIDE_STRATEGY','IDENTITY_CONFLICT','single_supported_lifecycle_category','UNKNOWN'],
        'codes_not_additive_across_categories':True,
        'facts_used':facts}
    if not same:
        report['state_key_difference']={'policy':'outside_frozen_unknown_v2','outside_frozen_only':True,
            'suspended_only_keys':int(merged._merge.eq('left_only').sum()),'st_only_keys':int(merged._merge.eq('right_only').sum()),
            'unknown_extra_suspension_days':int(extra.is_suspended.isna().sum()),'unknown_extra_st_days':int(extra.is_st.isna().sum()),
            'missing_fields_remain_unknown':True}
    return extra.sort_values(KEY).reset_index(drop=True),report
