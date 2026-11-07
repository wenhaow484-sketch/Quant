"""冻结 A/B/C 的输入及影响抽样；通过质量门之后才能接触监督数据。"""
from .experiment_plan import BASE_FEATURES
from .experiment_schedule import supervised_at


def model_features(frame,cell,*,decision,delay=False):
    if decision.get('status')!='eligible_for_frozen_exploration' or decision.get('reasons'):
        raise ValueError('独立抽样质量门阻断模型实验')
    base=frame.loc[:,list(BASE_FEATURES)].copy()
    if cell=='A':
        return base
    if cell not in ('B','C'):
        raise ValueError('未登记的模型格')
    prefix='delay4' if delay else 'supplier'
    for label,factor in [('profit','net_profit_to_assets_ttm'),('cash','operating_cash_to_assets_ttm')]:
        values=frame[prefix+'_'+label]
        if cell=='B':
            base[factor]=values
        else:
            base[label+'_available']=values.notna().astype('int8')
    return base


def supervised_inputs(frame,cell,start,cutoff,decision):
    features=model_features(frame,cell,decision=decision)
    eligible=supervised_at(frame,start,cutoff)
    return features.loc[eligible],frame.loc[eligible,'label_open_post_20']


def impact_sample(paired,metric,count=20):
    if metric not in ('paired_prediction_change','realized_account_contribution'):
        raise ValueError('结论影响量不在预设范围')
    result=[]
    for sign in (1,-1):
        magnitude=paired[metric]*sign
        tail=magnitude[magnitude>0].nlargest(count,keep='all')
        result.extend(paired.loc[tail.index].assign(impact_sign=sign,selection_metric=metric).to_dict('records'))
    return result
