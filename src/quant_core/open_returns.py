"""一套市场日历算法计算可配置后复权开盘收益；不模拟成交或处置。"""
import tomllib

import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .cross_month import _checked
from .research_dataset import KEY,_calendar
from .market_period import market_days,month_period
from .return_identity import identity_tables,identity_dates,identity_bridge_ids

POLICY='shsz-post-open-returns-v1'
IDENTITY_POLICY='shsz-post-open-returns-identity-v2'
FEATURES=('mom_5','mom_10','mom_20')


def checked_horizons(values):
    values=list(values)
    if not values or any(type(h) is not int or h<1 for h in values) or len(values)!=len(set(values)):
        raise ValueError('周期须为不重复的正整数')
    return tuple(sorted(values))


def return_config(settings):
    with (PROJECT_ROOT/'config/settings.example.toml').open('rb') as stream:default=tomllib.load(stream).get('research_returns',{})
    with settings.config_path.open('rb') as stream:local=tomllib.load(stream).get('research_returns',{})
    value={'horizons':[5,10,20],'default_horizon':20}|default|local
    value['horizons']=list(checked_horizons(value['horizons']))
    if type(value['default_horizon']) is not int or value['default_horizon'] not in value['horizons']:
        raise ValueError('默认主目标须属于配置周期')
    return value


def window_requirements(calendar,target_period,*,horizons=(5,10,20),feature_horizons=(5,10,20)):
    days=_calendar(calendar);target=market_days(days,month_period(target_period))
    horizons=checked_horizons(horizons);features=checked_horizons(feature_horizons)
    if not len(target):raise ValueError('研究月没有市场交易日')
    positions=days.get_indexer(target);left=int(positions.min())-max(features);right=int(positions.max())+max(horizons)+1
    required=days[max(0,left):min(len(days),right+1)]
    return {'target_period':target_period,'horizons':list(horizons),'feature_horizons':list(features),
        'entry_offset':1,'maximum_exit_offset':max(horizons)+1,
        'required_first_trade_day':required[0].strftime('%Y%m%d'),'required_last_trade_day':required[-1].strftime('%Y%m%d'),
        'required_months':sorted(set(required.strftime('%Y-%m'))),
        'calendar_left_sessions_missing':max(0,-left),'calendar_right_sessions_missing':max(0,right-len(days)+1),
        'calendar_complete':left>=0 and right<len(days),'research_ready':False}


def build_open_labels(features,tables,calendar,*,target_period,source_versions,bridge_coverage=(),
                      horizons=(5,10,20),default_horizon=20,delisted=None,identity_evidence=None):
    """T收盘后预测，T+1开盘到T+h+1开盘；未来事件不参与T日资格。"""
    horizons=checked_horizons(horizons)
    if default_horizon not in horizons:raise ValueError('主目标不在周期配置中')
    days=_calendar(calendar);period=month_period(target_period)
    versions=[v['period'] for v in source_versions]
    if len(versions)!=len(set(versions)):raise ValueError('同月只能选择一个Core版本')
    base=_checked(features,'特征锚点').sort_values(KEY).reset_index(drop=True)
    required=set(FEATURES)|{'features_valid','entry_candidate','historical_entry_candidate','feature_available_at','earliest_decision_at'}
    if not required.issubset(base) or set(base.trade_date.dt.strftime('%Y-%m'))!={period}:
        raise ValueError('须选择完整研究月的明确特征版本')
    frames={name:_checked(tables[name],name) for name in ('universe','status_daily','post_open')}
    frames=identity_tables(frames,identity_evidence)
    window_key='_return_id' if identity_evidence else 'stock_code'
    policy=IDENTITY_POLICY if identity_evidence else POLICY
    anchor=frames['universe'].loc[lambda f:f.trade_date.dt.strftime('%Y-%m').eq(period)].sort_values(KEY).reset_index(drop=True)
    if not base[KEY].equals(anchor[KEY]) or set(anchor.trade_date)!=set(market_days(days,period)):
        raise ValueError('标签不能改变研究时点候选分母')
    if any(set(f.trade_date.dt.strftime('%Y-%m'))-set(versions) for f in frames.values()):raise ValueError('输入超出明确月版本')
    if identity_evidence and ('security_id' not in base or not base.security_id.equals(anchor[window_key])):
        raise ValueError('动量与开盘标签的稳定身份不一致，须显式重建特征版本')
    codes=pd.Index(sorted(set(anchor[window_key])));rows=codes.get_indexer(anchor[window_key]);positions=days.get_indexer(base.trade_date)
    if (positions<0).any():raise ValueError('研究日不在市场日历')
    shape=(len(codes),len(days))
    def matrix(frame,column=None,default=np.nan,dtype=float):
        result=np.full(shape,default,dtype=dtype);part=frame.loc[frame[window_key].isin(codes)&frame.trade_date.isin(days)]
        rr=codes.get_indexer(part[window_key]);cc=days.get_indexer(part.trade_date)
        values=np.ones(len(part),dtype=dtype) if column is None else (pd.to_numeric(part[column],errors='coerce').to_numpy(dtype=float,na_value=np.nan) if dtype is float else part[column].fillna(default).to_numpy(dtype=dtype))
        result[rr,cc]=values;return result
    member=matrix(frames['universe'],default=False,dtype=bool)
    identity=matrix(frames['universe'],'identity_warning',default=False,dtype=bool)
    suspended=matrix(frames['status_daily'],'is_suspended');st=matrix(frames['status_daily'],'is_st')
    price=matrix(frames['post_open'],'open_post')
    reliable=matrix(frames['post_open'],'open_post_verified',default=False,dtype=bool)
    origin_s=suspended[rows,positions];origin_st=st[rows,positions];origin_identity=identity[rows,positions]
    entry=base.historical_entry_candidate.fillna(False).to_numpy(dtype=bool)&(origin_s==0)&(origin_st==0)&~origin_identity
    if not np.array_equal(entry,base.entry_candidate.to_numpy(dtype=bool)):
        raise ValueError('输入入场规则与T日状态不符，不允许未来标签改变候选')
    feature_fields=set(KEY)|set(FEATURES)|{'features_valid','entry_candidate','historical_entry_candidate','entry_status',
        'is_st','is_suspended','identity_warning','feature_available_at','earliest_decision_at','feature_time_verified',
        'source_bundle_id','calendar_version','origin_post_raw_batch_id','origin_plain_raw_batch_id','policy_version'}
    feature_fields.update('feature_valid_'+c.split('_')[1] for c in FEATURES)
    result=base[[c for c in base if c in feature_fields]].copy()
    if identity_evidence:
        result['security_id']=anchor[window_key]
        result['return_identity_evidence_id']=anchor['_return_identity_evidence']
    result['entry_candidate']=entry
    result['return_source_bundle_id']=fingerprint({'sources':source_versions,'calendar':days.strftime('%Y%m%d').tolist(),
        'horizons':list(horizons),'policy':policy,'identity':identity_evidence} if identity_evidence else
        {'sources':source_versions,'calendar':days.strftime('%Y%m%d').tolist(),'horizons':list(horizons),'policy':policy})
    entry_pos=positions+1;entry_ok=entry_pos<len(days);entry_clip=np.clip(entry_pos,0,len(days)-1)
    entry_dates=pd.Series(pd.NaT,index=result.index,dtype='datetime64[ns]');entry_dates.loc[entry_ok]=days[entry_pos[entry_ok]].to_numpy()
    result['label_open_post_entry_date']=entry_dates
    retired=pd.to_datetime(anchor[window_key].map(identity_dates(delisted,identity_evidence)))
    available=np.isin(days.strftime('%Y-%m'),versions)
    coverage={}
    for item in bridge_coverage:coverage.setdefault(tuple(item['periods']),set()).update(item['symbols'])
    reports={}
    for h in horizons:
        exit_pos=positions+h+1;boundary=(~entry_ok)|(exit_pos>=len(days));exit_clip=np.clip(exit_pos,0,len(days)-1)
        window=positions[:,None]+np.arange(1,h+2)[None,:];clipped=np.clip(window,0,len(days)-1)
        flags=suspended[rows[:,None],clipped];future_st=st[rows[:,None],clipped]
        first=price[rows,entry_clip];last=price[rows,exit_clip]
        reason=np.full(len(result),'ok_post_open_price_return',dtype=object)
        def mark(mask,text):reason[np.asarray(mask)&(reason=='ok_post_open_price_return')]=text
        mark(boundary,'calendar_right_boundary')
        mark(~available[clipped].all(axis=1),'missing_selected_month_context')
        future_delisted=(retired.notna()&retired.le(pd.Series(days[exit_clip]))).to_numpy()
        mark(future_delisted,'delisted_by_planned_exit')
        mark(identity[rows[:,None],clipped].any(axis=1)|origin_identity,'historical_identity_conflict')
        mark(flags[:,0]==1,'entry_suspended');mark(flags[:,-1]==1,'planned_exit_suspended')
        mark(~np.isfinite(flags).all(axis=1),'unknown_window_status')
        mark(~member[rows[:,None],clipped].all(axis=1),'historical_membership_gap')
        mark(~np.isfinite(first)|~np.isfinite(last)|(first<=0)|(last<=0),'missing_or_invalid_open_post')
        mark(~reliable[rows,entry_clip]|~reliable[rows,exit_clip],'unverified_open_post')
        for left,right in zip(sorted(set(days.strftime('%Y-%m'))),sorted(set(days.strftime('%Y-%m')))[1:]):
            cross=(days[entry_clip].strftime('%Y-%m')<=left)&(days[exit_clip].strftime('%Y-%m')>=right)
            allowed=coverage.get((left,right),set())
            if identity_evidence:allowed=identity_bridge_ids(frames['universe'],(left,right),allowed)
            mark(cross&~anchor[window_key].isin(allowed).to_numpy(),'unverified_open_post_bridge')
        with np.errstate(divide='ignore',invalid='ignore'):value=last/first-1
        valid=(reason=='ok_post_open_price_return')&np.isfinite(value)
        end_dates=pd.Series(pd.NaT,index=result.index,dtype='datetime64[ns]');end_dates.loc[~boundary]=days[exit_pos[~boundary]].to_numpy()
        prefix='label_open_post_';result[prefix+str(h)]=np.where(valid,value,np.nan)
        result[prefix+'valid_'+str(h)]=valid;result[prefix+'status_'+str(h)]=reason
        result[prefix+'exit_date_'+str(h)]=end_dates
        # 日线接口的历史到达时点未证实，保守在计划退出日收盘后成熟。
        result[prefix+'available_at_'+str(h)]=(end_dates+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
        segments={'origin_st':origin_st==1,'origin_suspended':origin_s==1,
            'future_suspension':(flags==1).any(axis=1),'known_delisted_by_exit':future_delisted}
        reports[str(h)]={'rows':len(result),'valid':int(valid.sum()),'missing':int((~valid).sum()),'missing_rate':float((~valid).mean()),
            'status_counts':pd.Series(reason).value_counts().astype(int).to_dict(),
            'segments':{name:{'rows':int(mask.sum()),'valid':int((valid&mask).sum()),'missing':int((~valid&mask).sum())} for name,mask in segments.items()},
            'entry_eligible_valid':int((entry&valid).sum()),'model_eligible_rows':int((entry&valid&result.features_valid.to_numpy(dtype=bool)).sum()),
            'formula':'open_post(T+h+1)/open_post(T+1)-1'}
    result['return_policy']=policy;result['label_open_post_time_verified']=False
    result['executable_label_verified']=False;result['research_ready']=False
    report={'policy_version':policy,'target_period':period,'rows':len(result),'horizons':list(horizons),'default_horizon':default_horizon,
        'feature_columns':list(FEATURES),'entry_candidate_rows':int(entry.sum()),'source_versions':source_versions,
        'source_bundle_id':str(result.return_source_bundle_id.iloc[0]),'horizon_statistics':reports,
        'window_plan':window_requirements(days,period,horizons=horizons),'structural_pass':True,'research_ready':False,
        'label_kind':'post_open_price_return_not_actual_execution_or_verified_cashflow_return',
        'label_available_time':'planned_exit_day_15:01_Asia/Shanghai_conservative_assumption_not_PIT_verified',
        'selection_bias_note':'label-valid training subset differs from historical entry universe; retain all anchor rows and segment counts',
        'market_calendar':days.strftime('%Y%m%d').tolist()}
    if identity_evidence:report['return_identity_evidence']=identity_evidence
    return result,report


def experiment_spec(*,horizon,horizons,feature_version,train_start,validation_start,test_start,test_end,model_parameters):
    if type(horizon) is not int or horizon not in checked_horizons(horizons) or not feature_version:
        raise ValueError('每次实验须明确一个已配置的主周期及特征版本')
    dates=[pd.Timestamp(d) for d in (train_start,validation_start,test_start,test_end)]
    dates=[d.tz_localize('Asia/Shanghai') if d.tzinfo is None else d.tz_convert('Asia/Shanghai') for d in dates]
    if any(a>=b for a,b in zip(dates,dates[1:])):raise ValueError('训练、验证、测试边界须严格递增')
    return {'kind':POLICY,'primary_horizon':horizon,'target':'label_open_post_'+str(horizon),'feature_columns':list(FEATURES),
        'feature_version':feature_version,'train_start':dates[0].isoformat(),'validation_start':dates[1].isoformat(),
        'test_start':dates[2].isoformat(),'test_end':dates[3].isoformat(),'model_parameters':model_parameters,
        'comparison_metrics':['out_of_sample_prediction','Top4_return','maximum_drawdown','turnover','transaction_cost'],
        'research_ready':False}


def experiment_masks(frame,spec):
    h=spec['primary_horizon'];target='label_open_post_'+str(h)
    if spec.get('kind')!=POLICY or spec.get('target')!=target or spec.get('feature_columns')!=list(FEATURES):raise ValueError('实验目标或特征白名单不符')
    boundaries=[pd.Timestamp(spec[k]) for k in ('train_start','validation_start','test_start','test_end')]
    if any(d.tzinfo is None for d in boundaries) or any(a>=b for a,b in zip(boundaries,boundaries[1:])):
        raise ValueError('实验边界须带时区并严格递增')
    mature=frame['label_open_post_available_at_'+str(h)]
    eligible=frame.entry_candidate&frame.features_valid&frame['label_open_post_valid_'+str(h)]&frame[target].notna()
    return {name:eligible&frame.earliest_decision_at.ge(start)&frame.earliest_decision_at.lt(end)&
        frame.feature_available_at.lt(frame.earliest_decision_at)&mature.lt(end)
        for name,start,end in zip(('train','validation','test'),boundaries,boundaries[1:])}
