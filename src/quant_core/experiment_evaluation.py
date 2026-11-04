"""原预测分数的日横截面评价与选择诊断；哈希名次不参与RankIC。"""
import numpy as np
import pandas as pd

from .experiment_inputs import json_values
from .top4_ranking import rank_candidates, tie_statistics


def evaluate_prediction_day(frame, model_name, contract, *, reversal=False):
    strategy = 'reversal' if reversal else 'xgb'
    ranked = rank_candidates(frame.assign(xgb=frame.score), strategy, contract)
    ordered = frame.loc[ranked.index].copy()
    ordered['rank'] = ranked['rank']
    ordered['raw_score'] = ranked['score']
    ordered['tie_key'] = ranked['tie_key']
    observed = ordered.loc[ordered.observed]
    label = 'label_open_post_20'
    result = dict(model=model_name,stage=frame.stage.iloc[0],trade_date=frame.trade_date.iloc[0],
        entry_date=frame.label_open_post_entry_date.iloc[0],decision_year=frame.earliest_decision_at.iloc[0].year,
        decision_month=frame.earliest_decision_at.iloc[0].strftime('%Y-%m'),candidates=len(frame),
        labels_observed=int(frame.observed.sum()),
        environment='nonnegative_median_mom20' if frame.mom_20.median()>=0 else 'negative_median_mom20')
    for name, use_rank in [('ic',False),('rank_ic',True)]:
        values = observed[['raw_score',label]]
        if use_rank:
            values = values.rank(method='average')
        result[name] = values.raw_score.corr(values[label]) if len(values)>=3 and values.nunique().gt(1).all() else np.nan
    buckets = np.arange(len(ordered))*5//len(ordered)
    for q in range(5):
        part = ordered.iloc[buckets==q]
        known = part.loc[part.observed,label]
        result.update({f'q{q+1}_selected':len(part),f'q{q+1}_observed':len(known),f'q{q+1}_return':known.mean()})
    for n in (4,10,20,50):
        part=ordered.head(n)
        known=part.loc[part.observed,label]
        result.update({f'top{n}_selected':len(part),f'top{n}_observed':len(known),
                       f'top{n}_return':known.mean(),f'top{n}_worst':known.min()})
    audit=tie_statistics(ranked,contract.max_positions)
    audit.update(model=model_name,stage=frame.stage.iloc[0])
    picks=ranked.head(contract.max_positions)[['trade_date','security_id','stock_code','rank','score','tie_key']].copy()
    picks['model']=model_name
    picks['stage']=frame.stage.iloc[0]
    tails=ordered.head(50)[['trade_date','security_id','stock_code','stage','rank','raw_score','observed',label,
                          'label_open_post_status_20','sample_reason']].copy()
    tails['model']=model_name
    missing=frame.loc[~frame.observed].groupby(['sample_reason','label_open_post_status_20'],dropna=False).size().reset_index(name='rows')
    missing=missing.assign(model=model_name,stage=frame.stage.iloc[0],trade_date=frame.trade_date.iloc[0])
    return result,audit,picks,tails,missing


def summarize_prediction_days(days):
    if days.empty:
        return dict(days=0)
    result=dict(days=len(days),candidates=int(days.candidates.sum()),labels_observed=int(days.labels_observed.sum()),
        label_unobserved_rate=float(1-days.labels_observed.sum()/days.candidates.sum()))
    for name in ('ic','rank_ic'):
        x=days[name].dropna()
        result[name]=dict(mean=x.mean(),sd=x.std(),positive_rate=x.gt(0).mean(),valid_dates=len(x))
    for group in [*[f'q{q}' for q in range(1,6)],*[f'top{n}' for n in (4,10,20,50)]]:
        x=days[group+'_return'].dropna()
        result[group]=dict(daily_equal_weight_quote_mean=x.mean(),valid_dates=len(x),
            selected=int(days[group+'_selected'].sum()),observed=int(days[group+'_observed'].sum()))
    result['q1_minus_q5']=(days.q1_return-days.q5_return).mean()
    return json_values(result)


def prediction_summaries(days,tails):
    summaries={}
    for (model,stage),part in days.groupby(['model','stage']):
        result=summarize_prediction_days(part)
        result['years']={str(k):summarize_prediction_days(g) for k,g in part.groupby('decision_year')}
        result['months']={str(k):summarize_prediction_days(g) for k,g in part.groupby('decision_month')}
        result['environments']={str(k):summarize_prediction_days(g) for k,g in part.groupby('environment')}
        selected=tails.loc[tails.model.eq(model)&tails.stage.eq(stage)]
        result['tails']={}
        for n in (4,10,20,50):
            sub=selected.loc[selected['rank'].le(n)]
            observed=sub.loc[sub.observed,'label_open_post_20']
            q05=observed.quantile(.05) if len(observed) else np.nan
            result['tails'][str(n)]=dict(selected=len(sub),observed=len(observed),
                missing=int((~sub.observed).sum()),worst=observed.min(),
                pooled_worst_5pct_mean=observed.loc[observed.le(q05)].mean(),
                quantiles=observed.quantile([.01,.05,.5,.95,.99]).to_dict())
        summaries[model+':'+stage]=json_values(result)
    return summaries
