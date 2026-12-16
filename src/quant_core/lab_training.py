"""Chronological fit, full candidate predictions and evaluations for one primary horizon."""
from uuid import uuid4

import numpy as np
import pandas as pd

from .experiment_samples import KEYS
from .cross_section import METHOD_VERSION, transform_features, transform_target
from .lab_data import save_frame
from .lab_spec import FIXED_ALGORITHMS, contract, resolved
from .lab_store import now
from .infra.artifacts import file_reference
from .ml_finance_panel import FEATURE_NAMES
from .top4_ranking import identity_tie_key, rank_candidates


HASH_SALT = 'quant-selection-control-v1'


def control_scores(frame):
    """固定信号日及稳定身份的 SHA-256 升序，精确排序后发布整数分数。"""
    keys = pd.DataFrame({'hash':[identity_tie_key(i, d, HASH_SALT) for i,d in
                        zip(frame.security_id,frame.trade_date)], 'security_id':frame.security_id},
                        index=frame.index)
    ordered = keys.sort_values(['hash','security_id'], kind='stable')
    return pd.Series(-np.arange(len(ordered),dtype=np.int64),index=ordered.index)


def bounds(p):
    return [pd.Timestamp(p[k]) for k in ('train','validation','evaluation')]+[pd.Timestamp(p['end'])+pd.Timedelta(days=1)]


def months(data,p):
    dates=data.dates(p['train'],p['end'])
    first=max(0,data.calendar.get_loc(dates[0])-1)
    return sorted(set(data.calendar[first:data.calendar.get_loc(dates[-1])+1].strftime('%Y-%m')) & data.marts.keys())


def samples(data,p,progress,keep):
    limits=bounds(p)
    chunks=[]
    counts={}
    for month in months(data,p):
        progress('读取模型输入 · '+month)
        f=data.monthly(month,p,include_entry_pool=True)
        f=f.loc[f.decision.ge(limits[0]) & f.decision.lt(limits[-1])].copy()
        for code,lo,hi in zip(('train','validation','diagnostic'),limits,limits[1:]):
            part=f.loc[f.decision.ge(lo)&f.decision.lt(hi)]
            scored=part.loc[part.scorable]
            for factor in p['factors']:
                tally=counts.setdefault((code,factor),[0,0,0,0])
                tally[0]+=len(scored)
                tally[1]+=int(scored[factor].notna().sum())
                tally[2]+=len(part)
                tally[3]+=int(part[factor].notna().sum())
        f=f.loc[f.scorable].drop(columns='scorable')
        if p['algorithm'] in FIXED_ALGORITHMS:
            f=f.loc[f.decision.ge(limits[1])]
        if keep and not f.empty:
            settings=resolved(p)
            f,names=transform_features(f,p['factors'],settings['feature_transform'],settings['mad_scale'],settings['missing_flags'])
            if p['algorithm'] not in ('SingleFactor','EqualRank'):
                for k in names:
                    f[k]=f[k].astype('float32')
            chunks.append(f)
    rows=[dict(stage=k[0],factor=k[1],candidates=n,valid=v,entry_candidates=e,entry_factor_valid=a)
          for k,(n,v,e,a) in counts.items()]
    return (pd.concat(chunks,ignore_index=True) if chunks else None),rows


def prepare(data,p,progress):
    if p['mode']=='coverage':
        versions=['v9','target_recovery_v1'] if any(k in FEATURE_NAMES for k in p['factors']) else [p['release']]
        return [dict(release=v,coverage=samples(data,p|{'release':v},progress,False)[1]) for v in versions]
    from .lab_windows import prepare_month
    custom=[int(f[4:]) for f in p['factors'] if f.startswith('mom_') and f not in ('mom_5','mom_10','mom_20')]
    results=[]
    for m in months(data,p):
        progress('生成并核验研究窗口 · '+m)
        record=prepare_month(data,m,p['horizon'],custom)
        results.append(dict(month=m,rows=record['rows'],effective=record['effective'],statuses=record['statuses']))
    return results


def xgboost_options(p):
    return dict(objective='reg:squarederror',tree_method='hist',device='cpu',max_depth=p['depth'],
        eta=p['learning_rate'],min_child_weight=100,subsample=1.,colsample_bytree=1.,seed=20261103,nthread=4,max_bin=128)


def fit(p,x,y,folder):
    algo=p['algorithm']
    if not len(y) or not np.isfinite(y).all() or np.isinf(x).any():
        raise ValueError('训练期没有成熟样本或含非有限值')
    if not np.isfinite(x).any(axis=0).all():
        raise ValueError('训练期内至少一个所选因子全部缺失')
    if algo=='XGBoost':
        import xgboost as xgb
        options=xgboost_options(p)
        matrix=xgb.QuantileDMatrix(x,label=y,feature_names=p.get('model_features',p['factors']),nthread=4,max_bin=128)
        model=xgb.train(options,matrix,num_boost_round=p['rounds'])
        file=folder/'model.ubj'
        model.save_model(file)
        restored=xgb.Booster(model_file=file)
        restored.set_param({'nthread':4})
        predict=restored.inplace_predict
        original=model.inplace_predict
    elif algo=='LightGBM':
        import lightgbm as lgb
        options=dict(objective='regression',metric='l2',verbosity=-1,max_depth=p['depth'],learning_rate=p['learning_rate'],
            num_leaves=p['leaves'],num_threads=4,deterministic=True,force_col_wise=True,seed=20261103)
        model=lgb.train(options,lgb.Dataset(x,label=y,feature_name=p.get('model_features',p['factors'])),num_boost_round=p['rounds'])
        file=folder/'model.txt'
        model.save_model(str(file))
        restored=lgb.Booster(model_file=str(file))
        predict=lambda mat:restored.predict(mat,num_threads=4)
        original=lambda mat:model.predict(mat,num_threads=4)
    else:
        from sklearn.impute import SimpleImputer
        from sklearn.preprocessing import StandardScaler
        from sklearn.linear_model import Ridge
        # 所有填补与缩放统计均来自当前拟合截止前的训练行。
        impute=SimpleImputer(strategy='median')
        scaler=StandardScaler()
        x_fit=scaler.fit_transform(impute.fit_transform(x.astype('float64')))
        model=Ridge(alpha=p['alpha'],solver='cholesky').fit(x_fit,y)
        file=folder/'ridge.npz'
        np.savez(file,median=impute.statistics_,center=scaler.mean_,scale=scaler.scale_,coef=model.coef_,bias=model.intercept_)
        with np.load(file,allow_pickle=False) as data:
            median,center,scale,coef,bias=[data[k] for k in ('median','center','scale','coef','bias')]
        def predict(mat):
            filled=np.where(np.isnan(mat),median,mat)
            return ((filled-center)/scale)@coef+bias
        original=lambda mat:model.predict(scaler.transform(impute.transform(mat.astype('float64'))))
    probe=x[:min(256,len(x))]
    np.testing.assert_allclose(predict(probe),original(probe),rtol=1e-8,atol=1e-10)
    return predict,file


def day_stats(part,h,stage,cfg):
    ranked=rank_candidates(part.rename(columns={'score':'xgb'}),'xgb',cfg)
    labels=part.loc[ranked.index,'target'].where(part.loc[ranked.index,'mature'])
    scores=ranked.score.loc[labels.notna()].rank()
    values=labels.dropna().rank()
    rank=scores.corr(values) if len(values)>=3 and values.nunique()>1 and scores.nunique()>1 else np.nan
    ic=ranked.score.loc[values.index].corr(labels.loc[values.index]) if np.isfinite(rank) else np.nan
    result=dict(trade_date=ranked.trade_date.iloc[0],stage=stage,horizon=h,candidates=len(part),pairs=len(values),ic=ic,rank_ic=rank)
    for q,g in labels.groupby(np.arange(len(labels))*5//len(labels)):
        result['q'+str(q+1)]=g.mean()
    return result,ranked['rank']


def train(data,p,out,progress):
    p=resolved(p)
    model_features=p['factors']+([f+'__missing' for f in p['factors']] if p['missing_flags'] else [])
    frame,coverage=samples(data,p,progress,True)
    if frame is None:
        raise ValueError('所选日期没有候选')
    limits=bounds(p)
    scoring=frame.loc[frame.decision.ge(limits[1])].copy()
    scoring['stage']=np.where(scoring.decision.lt(limits[2]),'validation','diagnostic')
    if scoring.empty or not scoring.stage.eq('diagnostic').any():
        raise ValueError('历史评价期没有候选')
    scoring['mature']=scoring.target.notna() & ((scoring.stage.eq('validation')&scoring.maturity.lt(limits[2]))|
        (scoring.stage.eq('diagnostic')&scoring.maturity.lt(limits[3])))
    group=scoring.decision.dt.to_period('Q').astype(str) if p['schedule']=='quarterly' else pd.Series('static',index=scoring.index)
    versions=[]
    scoring['score']=np.nan
    fits=scoring.groupby(group,sort=True)
    if p['algorithm']=='IdentityHash':
        for _,day in scoring.groupby('trade_date',sort=False):
            scores=control_scores(day)
            scoring.loc[scores.index,'score']=scores
        fits=()
    elif p['algorithm'] in ('SingleFactor','EqualRank'):
        if p['algorithm']=='SingleFactor':
            scoring['score']=scoring[p['factors'][0]]
        else:
            scoring['score']=scoring.groupby('trade_date')[p['factors']].rank(pct=True).mean(axis=1)
        fits=()
    for name,group_frame in fits:
        first=group_frame.decision.min().normalize()
        signal=data.calendar[data.calendar<first][-1]
        cutoff=min(limits[1],signal+pd.Timedelta(hours=15,minutes=1)) if not versions else signal+pd.Timedelta(hours=15,minutes=1)
        use=frame.decision.lt(cutoff)&frame.target.notna()&frame.maturity.lt(cutoff)
        folder=out/name
        folder.mkdir()
        progress('训练 '+p['algorithm']+' · '+name)
        target=transform_target(frame.loc[use],p['target_transform'])
        predict,file=fit(p|{'model_features':model_features},frame.loc[use,model_features].to_numpy(np.float32),target.to_numpy(np.float32),folder)
        scoring.loc[group_frame.index,'score']=predict(group_frame[model_features].to_numpy(np.float32))
        versions.append(dict(version=name,cutoff=str(cutoff),valid_from=str(first.date()),rows=int(use.sum()),model=file_reference(data.settings,file)))
    if not np.isfinite(scoring.score).all():
        raise ValueError('预测缺少分数')
    pred_id=uuid4().hex
    trained_at=now()
    cfg=contract(p,p['horizon'])
    parts={}
    metrics=[]
    for month,part in scoring.groupby(scoring.trade_date.dt.strftime('%Y-%m')):
        progress('评价逐日排序 · '+month)
        ranks=[]
        for (stage,_),g in part.groupby(['stage','trade_date']):
            result,r=day_stats(g,p['horizon'],stage,cfg)
            metrics.append(result)
            ranks.append(r)
        output=part[KEYS+['stage','score']].assign(rank=pd.concat(ranks))
        parts[month]=[save_frame(data.settings,out,'predictions_'+month,output)]
    return dict(id=pred_id,name=p['model_name'],registered_at=trained_at,trained_at=trained_at if versions else None,
        fit_parameters=xgboost_options(p)|{'rounds':p['rounds']} if p['algorithm']=='XGBoost' else {},
        horizon=p['horizon'],parts=parts,versions=versions,coverage=coverage,
        evaluation=save_frame(data.settings,out,'evaluation',pd.DataFrame(metrics)),algorithm=p['algorithm'],
        factors=p['factors'],release=p['release'],schedule=p['schedule'],model_features=model_features,
        score_factors=(p['factors'][:1] if p['algorithm']=='SingleFactor' else ([] if p['algorithm']=='IdentityHash' else p['factors'])),
        candidate_policy=p.get('candidate_policy','frozen_momentum'),
        control_salt=HASH_SALT if p['algorithm']=='IdentityHash' else None,
        preprocessing=dict(version=METHOD_VERSION,feature_transform=p['feature_transform'],mad_scale=p['mad_scale'],
                           missing_flags=p['missing_flags'],target_transform=p['target_transform']))
