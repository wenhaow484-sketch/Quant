"""独立重叠请求与明确Core版本对照；只验证，不改写任何价格。"""
import numpy as np
import pandas as pd


def compare_adjusted_bridge(core, probe, calendar, *, tolerance=1e-9):
    """逐证券检验统一乘数，并按完整市场窗口比较跨月5/10/20日收益。"""
    keys=['stock_code','trade_date']
    left=core[keys+['close_post']].copy()
    right=probe.rename(columns={'symbol':'stock_code','date':'trade_date','close':'close_post'})[keys+['close_post']].copy()
    for frame in (left,right):
        frame['trade_date']=pd.to_datetime(frame.trade_date.astype(str),format='mixed')
        if frame.duplicated(keys).any():raise ValueError('重叠价格存在重复业务键')
        frame['close_post']=pd.to_numeric(frame.close_post,errors='raise')
        if not (np.isfinite(frame.close_post)&frame.close_post.gt(0)).all():raise ValueError('重叠价格非有限正数')
    a=left.set_index(keys).close_post.sort_index();b=right.set_index(keys).close_post.sort_index()
    missing=a.index.difference(b.index);extra=b.index.difference(a.index)
    result={'pass':False,'expected_keys':len(a),'returned_keys':len(b),'missing_keys':len(missing),'extra_keys':len(extra),
            'missing_key_examples':[list(map(str,k)) for k in missing[:20]],
            'extra_key_examples':[list(map(str,k)) for k in extra[:20]],'tolerance':tolerance}
    if len(missing) or len(extra) or a.empty:return result|{'status':'FAIL_KEY_COVERAGE'}
    b=b.reindex(a.index);ratios=b/a
    summary=ratios.groupby(level='stock_code').agg(['min','max','median'])
    summary['relative_spread']=summary['max']/summary['min']-1
    summary['uniform']=summary.relative_spread.le(tolerance)
    summary['same_price_scale']=np.isclose(summary['median'],1.,rtol=tolerance,atol=0.)
    result.update(stock_count=len(summary),equal_price_keys=int(np.isclose(a,b,rtol=tolerance,atol=0.).sum()),
        uniform_codes=int(summary.uniform.sum()),changed_scale_codes=int((~summary.same_price_scale).sum()),
        nonuniform_codes=int((~summary.uniform).sum()),
        securities=summary.reset_index().to_dict('records'))
    # 统一倍数可消去；若每个月倍数不同，跨月收益必然改变，不能按月静默归一。
    normalized=b/ratios.groupby(level='stock_code').transform('median')
    days=pd.DatetimeIndex(pd.to_datetime(calendar))
    if days.has_duplicates or days.hasnans or not days.is_monotonic_increasing:raise ValueError('重叠交易日历不合法')
    if not set(a.index.get_level_values('trade_date')).issubset(set(days)):raise ValueError('价格在市场日历之外')
    days=days[(days>=a.index.get_level_values('trade_date').min())&(days<=a.index.get_level_values('trade_date').max())]
    arrays=[v.unstack('stock_code').reindex(days).to_numpy(dtype=float) for v in (a,b,normalized)]
    comparisons=[]
    for h in (5,10,20):
        returns=[]
        for values in arrays:
            valid=np.isfinite(values)&(values>0)
            counts=np.vstack([np.zeros((1,values.shape[1]),dtype=int),np.cumsum(valid,axis=0)])
            full=(counts[h+1:]-counts[:-h-1])==h+1
            with np.errstate(invalid='ignore',divide='ignore'):
                returns.append(np.where(full,values[h:]/values[:-h]-1,np.nan))
        crossing=(days[h:].to_period('M')!=days[:-h].to_period('M'))[:,None]
        good=crossing&np.isfinite(returns[0])&np.isfinite(returns[1])
        raw=np.abs(returns[0]-returns[1])[good];adjusted=np.abs(returns[0]-returns[2])[good]
        comparisons.append({'horizon':h,'cross_boundary_pairs':int(good.sum()),
            'codes_with_pairs':int(good.any(axis=0).sum()),
            'max_abs_return_diff':float(raw.max()) if len(raw) else None,
            'max_abs_return_diff_after_uniform_scale':float(adjusted.max()) if len(adjusted) else None,
            'pass':bool(len(raw) and raw.max()<=tolerance and adjusted.max()<=tolerance)})
    passed=bool(summary.uniform.all() and all(c['pass'] for c in comparisons))
    return result|{'pass':passed,'status':'PASS' if passed else 'FAIL_NONUNIFORM_OR_RETURN_CHANGE',
        'returns':comparisons,'price_transformation_applied':False,
        'scope_note':'same-key price continuity; suspension/identity/IPO research exclusions remain separate'}
