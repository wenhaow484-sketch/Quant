"""Daily pairwise cross-sectional tests with average ties and equal date weights."""
import warnings

import numpy as np
import pandas as pd

from .experiment_samples import KEYS

MIN_PAIRS = 20


def correlations(x, y):
    a = x - x.mean(axis=0)
    b = y - y.mean(axis=0)
    numerator = np.einsum('ij,ij->j',a,np.broadcast_to(b,a.shape))
    denominator = np.sqrt((a*a).sum(axis=0)*(b*b).sum(axis=0))
    return np.divide(numerator,denominator,out=np.full(a.shape[1],np.nan),where=denominator>0)


def paired_stats(x, y, rank_only=False):
    """Columns sharing the same pairs can also share the ranks of the response."""
    masks = np.isfinite(x) & np.isfinite(y[:,None])
    groups = {}
    for j,key in enumerate(np.packbits(masks,axis=0).T):
        groups.setdefault(key.tobytes(),[]).append(j)
    result = np.full((x.shape[1],2),np.nan)
    sizes = masks.sum(axis=0)
    for js in groups.values():
        if sizes[js[0]] < MIN_PAIRS:
            continue
        use = masks[:,js[0]]
        a = x[np.ix_(use, js)]
        b = y[use,None]
        if not rank_only:
            result[js,0] = correlations(a,b)
        result[js,1] = correlations(pd.DataFrame(a).rank().to_numpy(),pd.DataFrame(b).rank().to_numpy())
    return result,sizes


def daily_stats(frame, labels, by_horizon, stop):
    keys = frame[KEYS]
    if len(frame)!=len(labels) or not pd.MultiIndex.from_frame(keys).is_unique:
        raise ValueError('因子与标签的证券日不完整')
    targets = keys.merge(labels,on=KEYS,validate='one_to_one',how='left',indicator=True,sort=False)
    if not targets.pop('_merge').eq('both').all():
        raise ValueError('因子与标签身份不符')
    entry = pd.to_datetime(targets.label_open_post_entry_date)
    cutoff = pd.Timestamp(stop,tz='Asia/Shanghai') + pd.Timedelta(days=1)
    for h in by_horizon:
        valid = targets[f'label_open_post_valid_{h}'].eq(True)
        y = targets[f'label_open_post_{h}']
        mature = pd.to_datetime(targets[f'label_open_post_available_at_{h}'],utc=True)
        exit_day = pd.to_datetime(targets[f'label_open_post_exit_date_{h}'])
        if (valid & ~(np.isfinite(y) & entry.gt(keys.trade_date) & exit_day.gt(entry) &
                       mature.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize().ge(exit_day))).any():
            raise ValueError('有效收益的进出或成熟时钟不符')
        frame[f'y{h}'] = y.where(valid & mature.lt(cutoff)).to_numpy()
    rows = []
    for date,part in frame.loc[frame.entry_candidate].groupby('trade_date'):
        for h,names in by_horizon.items():
            x = part[names].to_numpy(dtype=float)
            measures,sizes = paired_stats(x,part[f'y{h}'].to_numpy(dtype=float))
            for j,name in enumerate(names):
                rows.append((date,name,h,len(x),np.isfinite(x[:,j]).sum(),sizes[j],*measures[j]))
    return pd.DataFrame(rows,columns=['date','factor','horizon','candidates','valid','pairs','ic','rank_ic'])


def aggregate(daily):
    return daily.groupby(['factor','horizon'],as_index=False).agg(
        ic=('ic','mean'),rank_ic=('rank_ic','mean'),days=('ic','count'),rank_days=('rank_ic','count'),
        pairs=('pairs','sum'),valid=('valid','sum'),candidates=('candidates','sum'))


def choose(agg):
    ordered = agg.assign(weak=agg[['ic','rank_ic']].min(axis=1,skipna=False)).sort_values(
        ['factor','weak','horizon'],ascending=[True,False,True],na_position='last')
    return ordered.drop_duplicates('factor').set_index('factor')


def stability(daily):
    usable = daily[['ic','rank_ic']].dropna()
    if usable.empty:
        return {}
    monthly = daily.groupby(daily.date.dt.to_period('M'))[['ic','rank_ic']].mean().dropna()
    x = usable.to_numpy()
    block = 42
    bounds = [[None,None],[None,None]]
    if len(x) >= block:
        # Moving blocks of consecutive paired observations; identical draws for IC and RankIC.
        rng = np.random.default_rng(20261122)
        cumulative = np.vstack([np.zeros(2),x.cumsum(axis=0)])
        full,rest = divmod(len(x),block)
        starts = rng.integers(0,len(x)-block+1,size=(1000,full))
        sums = (cumulative[starts+block]-cumulative[starts]).sum(axis=1)
        if rest:
            tail = rng.integers(0,len(x)-rest+1,size=1000)
            sums += cumulative[tail+rest]-cumulative[tail]
        bounds = np.quantile(sums/len(x),[.025,.975],axis=0).T.tolist()
    return dict(months=len(monthly),positive_ic_months=int(monthly.ic.gt(0).sum()),
                positive_rank_months=int(monthly.rank_ic.gt(0).sum()),block_days=block,
                ic_ci=bounds[0],rank_ic_ci=bounds[1])


def clean_table(frame):
    import json
    with warnings.catch_warnings():
        return json.loads(frame.to_json(orient='records',date_format='iso',double_precision=15))
