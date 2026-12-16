"""按完整市场日历构建跨月候选Mart；不联网，不训练，不补价或删困难样本。"""
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .market_period import month_period,market_days
from .research_dataset import KEY,_calendar,is_shsz_ashare
from .return_identity import identity_tables,identity_dates

POLICY='shsz-cross-month-research-v1'
IDENTITY_POLICY='shsz-cross-month-research-identity-v2'
FEATURE_COLUMNS=('mom_5','mom_10','mom_20','is_st','is_suspended')


def window_plan(calendar,target_period):
    days=_calendar(calendar);period=month_period(target_period);target=market_days(days,period)
    if not len(target):raise ValueError('目标月没有已证明的市场交易日')
    positions=days.get_indexer(target);left=positions.min()-20;right=positions.max()+20
    required=days[max(0,left):min(len(days),right+1)]
    return {'target_period':period,'research_dates':target.strftime('%Y%m%d').tolist(),
        'required_first_trade_day':required[0].strftime('%Y%m%d'),'required_last_trade_day':required[-1].strftime('%Y%m%d'),
        'required_months':sorted(set(required.strftime('%Y-%m'))),
        'calendar_left_sessions_missing':max(0,-int(left)),
        'calendar_right_sessions_missing':max(0,int(right)-len(days)+1),
        'market_calendar_complete_for_requested_windows':bool(left>=0 and right<len(days)),
        'feature_horizons':[5,10,20],'label_horizons':[5,20],
        'return_kind':'post_close_to_close_valuation_not_execution_return',
        'feature_time_policy':'15:01_Asia_Shanghai_assumption_not_verified_vendor_arrival',
        'earliest_decision':'next_market_session_09:30_not_same_close','research_ready':False}


def _checked(frame,name):
    if not set(KEY).issubset(frame):raise ValueError(name+'缺少业务键')
    frame=frame.copy();frame['trade_date']=pd.to_datetime(frame.trade_date).dt.normalize()
    if frame[KEY].isna().any().any() or frame.duplicated(KEY).any():raise ValueError(name+'存在空键或重复版本')
    if not frame.stock_code.map(is_shsz_ashare).all():raise ValueError('跨月输入超出沪深普通A股范围')
    return frame


def has_window_event(mask,rows,start,end):
    """闭区间内有任一标记；按日累计，内存不随证券日数乘窗口长度增长。"""
    sums=mask.cumsum(axis=-1,dtype=np.int32)
    if mask.ndim==1:
        return sums[end]-np.where(start==0,0,sums[np.maximum(start-1,0)])>0
    before=sums[rows,np.maximum(start-1,0)]
    return sums[rows,end]-np.where(start==0,0,before)>0


def build_cross_month(tables,calendar,*,target_period,source_versions,listed=None,delisted=None,identity_evidence=None,
                      extra_momentum=()):
    period=month_period(target_period);days=_calendar(calendar);plan=window_plan(days,period)
    versions=[v['period'] for v in source_versions]
    if len(versions)!=len(set(versions)):raise ValueError('同月只能显式选择一个快照版本')
    required={'universe','daily_prices','adjusted_close','status_daily'}
    if not required.issubset(tables):raise ValueError('跨月缺少必要Core表')
    tables={name:_checked(tables[name],name) for name in required}
    tables=identity_tables(tables,identity_evidence)
    window_key='_return_id' if identity_evidence else 'stock_code'
    if any(set(f.trade_date.dt.strftime('%Y-%m'))-set(versions) for f in tables.values()):
        raise ValueError('输入行不属于显式选定的月版本')
    anchor=tables['universe'].loc[tables['universe'].trade_date.dt.strftime('%Y-%m').eq(period)].copy()
    anchor=anchor.sort_values(KEY).reset_index(drop=True)
    if not len(anchor) or set(anchor.trade_date)!=set(market_days(days,period)):
        raise ValueError('目标历史池没有覆盖目标月全部交易日')
    if not anchor.trade_date.isin(days).all():raise ValueError('目标样本不在市场日历')
    codes=pd.Index(sorted(set(anchor[window_key])));rows=codes.get_indexer(anchor[window_key])
    positions=days.get_indexer(anchor.trade_date);shape=(len(codes),len(days))
    def matrix(frame,column=None,default=np.nan,dtype=float):
        result=np.full(shape,default,dtype=dtype)
        part=frame.loc[frame[window_key].isin(codes)&frame.trade_date.isin(days)]
        r=codes.get_indexer(part[window_key]);c=days.get_indexer(part.trade_date)
        if column is None:values=np.ones(len(part),dtype=dtype)
        elif dtype is float:values=pd.to_numeric(part[column],errors='coerce').to_numpy(dtype=float,na_value=np.nan)
        else:values=part[column].fillna(default).to_numpy(dtype=dtype)
        result[r,c]=values
        return result
    universe=tables['universe'];state=tables['status_daily'];prices=tables['adjusted_close']
    close=matrix(prices,'close_post');member=matrix(universe,default=False,dtype=bool)
    identity=matrix(universe,'identity_warning',default=False,dtype=bool)
    suspended=matrix(state,'is_suspended');st=matrix(state,'is_st')
    current_close=close[rows,positions];current_suspended=suspended[rows,positions];current_st=st[rows,positions]
    origin_identity=identity[rows,positions]
    dates=anchor.trade_date
    result=anchor[KEY].copy()
    policy=IDENTITY_POLICY if identity_evidence else POLICY
    if identity_evidence:
        result['security_id']=anchor[window_key]
        result['return_identity_evidence_id']=anchor['_return_identity_evidence']
    result['is_st']=pd.Series(current_st).map({0.:False,1.:True}).astype('boolean')
    result['is_suspended']=pd.Series(current_suspended).map({0.:False,1.:True}).astype('boolean')
    result['identity_warning']=origin_identity
    # 入场只用研究日当时状态与历史T证据；未来标签/退市结果从不参与该规则。
    historical_entry=anchor.entry_candidate.astype('boolean').fillna(False).to_numpy(dtype=bool)
    entry=historical_entry & (current_st==0) & (current_suspended==0) & ~origin_identity
    result['historical_entry_candidate']=historical_entry
    result['entry_candidate']=entry
    entry_reason=np.full(len(result),'eligible_under_current_day_rules',dtype=object)
    entry_reason[~historical_entry]='historical_membership_or_tradability'
    entry_reason[current_st==1]='st_excluded'
    entry_reason[current_suspended==1]='origin_suspended'
    entry_reason[~np.isfinite(current_st)|~np.isfinite(current_suspended)]='unknown_current_status'
    entry_reason[origin_identity]='historical_identity_conflict'
    result['entry_status']=entry_reason
    result['keep_existing_position']=True
    listed=identity_dates(listed,identity_evidence);delisted=identity_dates(delisted,identity_evidence)
    listed_dates=pd.to_datetime(anchor[window_key].map(listed));delisted_dates=pd.to_datetime(anchor[window_key].map(delisted))
    available_months=np.isin(days.strftime('%Y-%m'),versions)
    calendar_version=fingerprint(days.strftime('%Y%m%d').tolist())
    source_bundle=fingerprint({'core':source_versions,'calendar':calendar_version,'identity':identity_evidence,'policy':policy}
        if identity_evidence else {'core':source_versions,'calendar':calendar_version})
    result['source_bundle_id']=source_bundle
    result['calendar_version']=calendar_version
    # 原点Raw键 + 显式Core清单中的全部Raw lineage，可复现每一个窗口。
    for name,column,target in [('adjusted_close','raw_batch_id','origin_post_raw_batch_id'),
                               ('daily_prices','raw_batch_id','origin_plain_raw_batch_id')]:
        index=tables[name].set_index(KEY)[column]
        result[target]=pd.MultiIndex.from_frame(anchor[KEY]).map(index)
    if any(type(h) is not int or h<=0 for h in extra_momentum):
        raise ValueError('动量窗口必须是正整数')
    backward = tuple(dict.fromkeys((5,10,20,*extra_momentum)))
    for horizon,forward in [(h,False) for h in backward]+[(5,True),(20,True)]:
        left=positions if forward else positions-horizon
        right=positions+horizon if forward else positions
        boundary=(left<0)|(right>=len(days))
        lo,hi=np.maximum(left,0),np.minimum(right,len(days)-1)
        reason=np.full(len(result),'ok_close_valuation' if forward else 'ok_after_close',dtype=object)
        def mark(mask,text):
            # 保存最高优先级的主因；已证实原因覆盖一般缺失，样本不删。
            reason[mask]=text
        mark(has_window_event(~np.isfinite(close)|(close<=0),rows,lo,hi),'missing_or_invalid_price')
        mark(has_window_event(~member,rows,lo,hi),'historical_membership_gap')
        mark(has_window_event(~np.isfinite(suspended),rows,lo,hi),'unknown_window_status')
        mark(has_window_event(suspended==1,rows,lo,hi),'suspension_in_label_window' if forward else 'historical_suspension')
        mark(has_window_event(~available_months,rows,lo,hi),'missing_selected_month_context')
        mark(has_window_event(identity,rows,lo,hi),'identity_in_label_window' if forward else 'historical_identity_conflict')
        if not forward:
            start=pd.Series(days[np.clip(positions-horizon,0,len(days)-1)])
            mark((listed_dates.notna()&listed_dates.le(dates)&listed_dates.gt(start)).to_numpy(),'insufficient_listing_history')
        else:
            end=pd.Series(days[np.clip(positions+horizon,0,len(days)-1)])
            mark((delisted_dates.notna()&delisted_dates.gt(dates)&delisted_dates.le(end)).to_numpy(),'delisted_before_horizon')
        mark(current_suspended==1,'origin_suspended')
        mark(origin_identity,'historical_identity_conflict')
        mark(boundary,'calendar_right_boundary' if forward else 'calendar_left_boundary')
        valid=np.isin(reason,['ok_close_valuation','ok_after_close'])
        end_position=positions+horizon if forward else positions-horizon
        other=close[rows,np.clip(end_position,0,len(days)-1)]
        with np.errstate(divide='ignore',invalid='ignore'):
            returns=other/current_close-1 if forward else current_close/other-1
        valid &= np.isfinite(returns)
        returns=np.where(valid,returns,np.nan)
        prefix='label_' if forward else 'mom_'
        result[prefix+str(horizon)]=returns
        result[('label_status_' if forward else 'momentum_status_')+str(horizon)]=reason
        result[('label_complete_' if forward else 'feature_valid_')+str(horizon)]=valid
        if forward:
            target=pd.Series(pd.NaT,index=result.index,dtype='datetime64[ns]')
            target.loc[~boundary]=days[end_position[~boundary]].to_numpy()
            result['label_end_date_'+str(horizon)]=target
            result['label_available_at_'+str(horizon)]=(target+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    result['features_valid']=result[['feature_valid_5','feature_valid_10','feature_valid_20']].all(axis=1)&np.isfinite(current_st)&np.isfinite(current_suspended)
    result['labels_complete']=result[['label_complete_5','label_complete_20']].all(axis=1)
    result['feature_available_at']=(dates+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    next_days=pd.Series(pd.NaT,index=result.index,dtype='datetime64[ns]')
    exists=positions+1<len(days);next_days.loc[exists]=days[positions[exists]+1].to_numpy()
    result['earliest_decision_at']=(next_days+pd.Timedelta(hours=9,minutes=30)).dt.tz_localize('Asia/Shanghai')
    result['feature_time_verified']=False
    result['label_kind']='post_close_to_close_valuation'
    result['executable_label_verified']=False
    result['policy_version']=policy;result['research_ready']=False
    report={'policy_version':policy,'target_period':period,'rows':len(result),
        'historical_stock_count':int(anchor.stock_code.nunique()),'source_versions':source_versions,'source_bundle_id':source_bundle,
        'feature_columns':list(FEATURE_COLUMNS),'window_plan':plan,'calendar_version':calendar_version,
        'market_calendar':days.strftime('%Y%m%d').tolist(),
        'missing_context_months':sorted(set(plan['required_months'])-set(versions)),
        'nonnull_values':{c:int(result[c].notna().sum()) for c in ('mom_5','mom_10','mom_20','label_5','label_20')},
        'window_status_counts':{c:result[c].value_counts().astype(int).to_dict() for c in result if c.startswith(('momentum_status_','label_status_'))},
        'entry_candidate_rows':int(result.entry_candidate.sum()),'features_valid_rows':int(result.features_valid.sum()),
        'labels_complete_rows':int(result.labels_complete.sum()),'duplicate_keys':0,
        'structural_pass':True,'research_ready':False,'ready_for_training':False,
        'limitations':['candidate_core_not_research_admission','historical_availability_assumed_not_PIT_proved',
            'future_labels_are_valuation_not_executable_returns','no_imputation_or_sample_deletion',
            'strict_suspension_window_null_policy','no_xgboost_training']}
    if identity_evidence:report['return_identity_evidence']=identity_evidence
    return result,report


def training_mask(frame,validation_start,horizon=20):
    if horizon not in (5,20):raise ValueError('未声明的标签跨度')
    boundary=pd.Timestamp(validation_start)
    if boundary.tzinfo is None:boundary=boundary.tz_localize('Asia/Shanghai')
    return (frame.earliest_decision_at.lt(boundary)&frame.feature_available_at.lt(boundary)&
        frame['label_available_at_'+str(horizon)].lt(boundary)&frame['label_complete_'+str(horizon)]&frame.features_valid)
