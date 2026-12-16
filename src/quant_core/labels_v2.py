"""历史V2复现兼容层，冻结口径；新收益预测使用open_returns，不扩展延迟/终值目标。"""
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .cross_month import FEATURE_COLUMNS
from .research_dataset import _calendar,KEY

POLICY='shsz-open-attempt-labels-v2-daily-evidence-v1'


def _tri_any(positive,known):
    values=positive.any(axis=1).astype(object)
    values[~known.all(axis=1)&~positive.any(axis=1)]=pd.NA
    return pd.Series(values,dtype='boolean')


def build_labels_v2(base,tables,calendar,*,source_versions,delisted=None,max_exit_delay=20,settlements=None):
    if type(max_exit_delay) is not int or not 0<=max_exit_delay<=60:raise ValueError('退出观察上限应为0—60市场日')
    days=_calendar(calendar);out=base.copy().reset_index(drop=True)
    out['trade_date']=pd.to_datetime(out.trade_date)
    if out.duplicated(KEY).any() or out.empty or not out.trade_date.isin(days).all():raise ValueError('标签锚点/市场日历不合法')
    if not set(FEATURE_COLUMNS+('entry_candidate','label_20')).issubset(out):raise ValueError('必须保留既有特征/历史入场/估值标签')
    for name in ('daily_prices','status_daily','universe'):
        if tables[name].duplicated(KEY).any():raise ValueError('V2输入存在重复版本业务键')
        if not pd.DatetimeIndex(pd.to_datetime(tables[name].trade_date)).isin(days).all():raise ValueError('Core包含显式市场日历外日期')
    codes=pd.Index(sorted(set(out.stock_code)));rows=codes.get_indexer(out.stock_code);positions=days.get_indexer(out.trade_date)
    shape=(len(codes),len(days))
    def matrix(frame,column,default=np.nan):
        values=np.full(shape,default,dtype=float)
        part=frame.loc[frame.stock_code.isin(codes)&frame.trade_date.isin(days)]
        values[codes.get_indexer(part.stock_code),days.get_indexer(part.trade_date)]=pd.to_numeric(part[column],errors='coerce').to_numpy(dtype=float,na_value=np.nan)
        return values
    plain=tables['daily_prices'];state=tables['status_daily'];universe=tables['universe']
    open_price=matrix(plain,'open');suspended=matrix(state,'is_suspended');st=matrix(state,'is_st')
    flag=matrix(plain,'trade_status_native');volume=matrix(plain,'volume_shares')
    upper=matrix(plain,'limit_up');lower=matrix(plain,'limit_down');identity=matrix(universe,'identity_warning')
    retirement=pd.to_datetime(pd.Series(codes).map(delisted or {}))
    retired=np.zeros(shape,dtype=bool)
    for index,date in enumerate(retirement):
        if pd.notna(date):retired[index]=days>=date
    conflict=((suspended==1)&(flag==0))|((suspended==0)&(flag==1))
    def open_state(side):
        valid=np.isfinite(open_price)&(open_price>0)&(suspended==0)&(flag==0)&(volume>0)&(identity==0)
        bound=upper if side=='buy' else lower
        valid &= np.isfinite(bound)&(bound>0)
        values=np.where(valid,0,5)
        adverse=(open_price>=upper-1e-8) if side=='buy' else (open_price<=lower+1e-8)
        values[valid&adverse]=2
        values[(suspended==1)|(flag==1)]=1
        values[identity==1]=4;values[retired]=3;values[conflict]=5
        return values
    buy_state,sell_state=open_state('buy'),open_state('sell')
    def gather(values,offsets,unknown=np.nan):
        indices=positions[:,None]+np.array(offsets)[None,:]
        outside=(indices<0)|(indices>=len(days))
        result=values[rows[:,None],np.clip(indices,0,len(days)-1)].astype(float)
        result[outside]=unknown
        return result
    def date_at(offset):
        indices=positions+offset;result=pd.Series(pd.NaT,index=out.index,dtype='datetime64[ns]')
        good=(indices>=0)&(indices<len(days));result.loc[good]=days[indices[good]].to_numpy()
        return result
    entry_date,holding_end,exit_date=date_at(1),date_at(20),date_at(21)
    entry_state=gather(buy_state,[1],5)[:,0].astype(int);exit_state=gather(sell_state,[21],5)[:,0].astype(int)
    historical=out.entry_candidate.astype('boolean').fillna(False).to_numpy(dtype=bool)
    entry_ok=historical&(entry_state==0)
    labels=np.array(['price_quote_eligible_unverified_execution','suspended_under_daily_status','adverse_limit_execution_unknown',
                     'known_delisted','identity_conflict','missing_or_unknown_open_evidence'])
    out['entry_attempt_state_v2']=labels[entry_state]
    out.loc[~historical,'entry_attempt_state_v2']='historical_entry_ineligible'
    out['planned_exit_state_v2']=labels[exit_state]
    out['entry_attempt_price_eligible_v2']=entry_ok
    out['planned_exit_price_eligible_v2']=exit_state==0
    out['entry_trade_date_v2']=entry_date;out['holding_end_date_v2']=holding_end;out['planned_exit_date_v2']=exit_date
    out['holding_market_days_v2']=20
    # 入场d[t+1]、完整持有d[t+1]...d[t+20]，退出d[t+21]；停牌不移动市场时钟。
    entry_open=gather(open_price,[1])[:,0];exit_open=gather(open_price,[21])[:,0]
    with np.errstate(divide='ignore',invalid='ignore'):
        nominal=exit_open/entry_open-1
    quotes=np.isfinite(entry_open)&(entry_open>0)&np.isfinite(exit_open)&(exit_open>0)
    out['open_to_open_quote_return_v2']=np.where(quotes,nominal,np.nan)
    out['planned_open_return_candidate_v2']=np.where(entry_ok&(exit_state==0)&quotes,nominal,np.nan)
    future=gather(suspended,range(1,21));prior=gather(suspended,range(0,20))
    future_st=gather(st,range(1,21));prior_st=gather(st,range(0,20))
    out['event_suspended_any_20_v2']=_tri_any(future==1,np.isfinite(future))
    out['event_resumed_20_v2']=_tri_any((prior==1)&(future==0),np.isfinite(prior)&np.isfinite(future))
    out['event_st_any_20_v2']=_tri_any(future_st==1,np.isfinite(future_st))
    out['event_new_st_20_v2']=_tri_any((prior_st==0)&(future_st==1),np.isfinite(prior_st)&np.isfinite(future_st))
    obstacles=gather(sell_state,range(1,21),5)
    out['event_exit_obstacle_20_v2']=_tri_any((obstacles>0)&(obstacles<5),obstacles!=5)
    out['event_plan_exit_obstacle_v2']=pd.Series(np.where(exit_state==5,pd.NA,exit_state!=0),dtype='boolean')
    retirement_rows=pd.to_datetime(out.stock_code.map(delisted or {}))
    # 只有可追溯官方事实能证明摘牌；没有列在已知名单不等于未来不会摘牌。
    known_retirement=retirement_rows.notna()
    delist_event=known_retirement&retirement_rows.gt(out.trade_date)&retirement_rows.le(exit_date)
    out['event_delisted_before_exit_v2']=pd.Series(np.where(delist_event,True,pd.NA),dtype='boolean')
    out['delisting_coverage_complete_v2']=False
    wait=gather(sell_state,range(21,22+max_exit_delay),5).astype(int)
    available=wait==0;any_exit=available.any(axis=1);first=available.argmax(axis=1)
    prior_unknown=np.cumsum(wait==5,axis=1)- (wait==5)
    unknown_before=prior_unknown[np.arange(len(out)),first]>0
    candidate=entry_ok&any_exit&~unknown_before
    chosen=positions+21+first
    chosen_open=open_price[rows,np.clip(chosen,0,len(days)-1)]
    out['candidate_exit_delay_market_days_v2']=pd.Series(np.where(candidate,first,np.nan),dtype='Float64')
    out['candidate_exit_date_v2']=pd.Series(pd.NaT,index=out.index,dtype='datetime64[ns]')
    out.loc[candidate,'candidate_exit_date_v2']=days[chosen[candidate]].to_numpy()
    with np.errstate(divide='ignore',invalid='ignore'):
        delayed=chosen_open/entry_open-1
    out['delayed_open_return_candidate_v2']=np.where(candidate,delayed,np.nan)
    status=np.full(len(out),'exit_unobserved_or_censored',dtype=object)
    status[unknown_before]='unknown_before_candidate_exit'
    status[candidate&(first==0)]='on_schedule_price_candidate'
    status[candidate&(first>0)]='delayed_price_candidate_not_actual_fill'
    status[~entry_ok]='entry_not_established'
    out['exit_resolution_v2']=status
    out['exit_observation_complete_v2']=(wait!=5).all(axis=1)
    out['signal_calculated_at_v2']=out.feature_available_at
    out['entry_order_window_start_v2']=(entry_date+pd.Timedelta(hours=9,minutes=15)).dt.tz_localize('Asia/Shanghai')
    out['entry_auction_deadline_v2']=(entry_date+pd.Timedelta(hours=9,minutes=25)).dt.tz_localize('Asia/Shanghai')
    out['opening_price_timestamp_verified_v2']=False
    # 日线open可为较晚首笔成交，且判定使用全日状态/量；不得把报价候选认作09:31已知。
    out['entry_outcome_available_at_v2']=(entry_date+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    out['planned_label_available_at_v2']=(exit_date+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    out['event_label_available_at_v2']=(holding_end+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    out['delayed_label_available_at_v2']=(out.candidate_exit_date_v2+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    out['opening_auction_fill_verified_v2']=False;out['corporate_action_cashflows_verified_v2']=False
    out['actual_fills_verified_v2']=False
    out['actual_exit_return_v2']=np.nan;out['terminal_valuation_return_v2']=np.nan
    out['final_recovery_state_v2']='UNKNOWN_NO_VERIFIED_SETTLEMENT'
    out['settlement_evidence_id_v2']=pd.Series(None,index=out.index,dtype='object')
    out['final_return_available_at_v2']=pd.Series(pd.NaT,index=out.index,dtype='datetime64[ns, Asia/Shanghai]')
    if settlements is not None and len(settlements):
        apply_settlements(out,settlements)
    out['label_v2_policy']=POLICY;out['research_ready']=False
    out['label_v2_source_bundle']=fingerprint({'sources':source_versions,'calendar':days.strftime('%Y%m%d').tolist(),
        'policy':POLICY,'delay':max_exit_delay,'settlements':[] if settlements is None else settlements.astype(str).to_dict('records')})
    report={'policy_version':POLICY,'rows':len(out),'source_versions':source_versions,'max_exit_delay':max_exit_delay,
        'features_unchanged':out[list(FEATURE_COLUMNS)+['entry_candidate','label_20']].equals(base.reset_index(drop=True)[list(FEATURE_COLUMNS)+['entry_candidate','label_20']]),
        'nonnull_counts':{c:int(out[c].notna().sum()) for c in ('open_to_open_quote_return_v2','planned_open_return_candidate_v2','delayed_open_return_candidate_v2','actual_exit_return_v2','terminal_valuation_return_v2')},
        'entry_states':out.entry_attempt_state_v2.value_counts().to_dict(),'exit_states':out.exit_resolution_v2.value_counts().to_dict(),
        'event_counts':{c:{str(k):int(v) for k,v in out[c].value_counts(dropna=False).items()} for c in out if c.startswith('event_') and not c.endswith('at_v2')},
        'source_state_conflicts':int(conflict.sum()),'structural_pass':not bool(conflict.any()),'research_ready':False,
        'limitations':['daily_open_is_not_verified_opening_auction_fill','raw_open_ratio_ignores_corporate_actions_and_costs',
            'no_verified_post_open_intraday_adjustment_factor','False_delisting_not_inferred_from_missing_evidence',
            'adverse_limit_is_conservative_obstacle_not_proof_of_no_fill','delayed_candidates_do_not_prove_actual_exit',
            'availability_times_assumed_not_vendor_PIT','no_default_total_loss_or_row_deletion']}
    return out,report


def apply_settlements(frame,settlements):
    required=set(KEY+['entry_date','exit_date','entry_cash_total','exit_cash_net','dividend_cash','terminal_value',
                      'kind','known_at','evidence_id','evidence_uri','cashflows_complete','fills_verified'])
    if not required.issubset(settlements) or settlements.duplicated(KEY).any():raise ValueError('最终回收证据缺字段或重复')
    for row in settlements.to_dict('records'):
        mask=frame.stock_code.eq(row['stock_code'])&frame.trade_date.eq(pd.Timestamp(row['trade_date']))
        if mask.sum()!=1:raise ValueError('退出证据不属于一个明确原始样本')
        index=frame.index[mask][0];entry=pd.Timestamp(row['entry_date']);exit_day=pd.Timestamp(row['exit_date'])
        known=pd.Timestamp(row['known_at'])
        if known.tzinfo is None:raise ValueError('退出证据可用时间必须带时区')
        if (not row['evidence_id'] or not row['evidence_uri'] or row['cashflows_complete'] is not True or
            row['fills_verified'] is not True or entry!=frame.loc[index,'entry_trade_date_v2'] or exit_day<entry or
            known.tz_convert('Asia/Shanghai').date()<exit_day.date() or row['kind'] not in ('REALIZED_EXIT','VERIFIED_TERMINAL_VALUATION')):
            raise ValueError('最终回收证据时点/成交/现金流范围未验证')
        cash=np.array([row[k] for k in ('entry_cash_total','exit_cash_net','dividend_cash','terminal_value')],dtype=float)
        if not np.isfinite(cash).all() or cash[0]<=0 or (cash[1:]<0).any():raise ValueError('退出现金流非法')
        if row['kind']=='REALIZED_EXIT' and cash[3]!=0:raise ValueError('实际退出不能混入未实现终值')
        result=(cash[1]+cash[2]+cash[3])/cash[0]-1
        column='actual_exit_return_v2' if row['kind']=='REALIZED_EXIT' else 'terminal_valuation_return_v2'
        frame.loc[index,column]=result;frame.loc[index,'settlement_evidence_id_v2']=str(row['evidence_id'])
        frame.loc[index,'final_recovery_state_v2']=row['kind']
        frame.loc[index,'corporate_action_cashflows_verified_v2']=True
        frame.loc[index,'actual_fills_verified_v2']=True
        frame.loc[index,'opening_auction_fill_verified_v2']=row.get('opening_auction_verified') is True
        frame.loc[index,'final_return_available_at_v2']=known.tz_convert('Asia/Shanghai')


def label_training_mask(frame,validation_start,*,target,allow_price_assumptions=False):
    targets={'actual_exit_return_v2':'final_return_available_at_v2','terminal_valuation_return_v2':'final_return_available_at_v2',
        'planned_open_return_candidate_v2':'planned_label_available_at_v2',
        'delayed_open_return_candidate_v2':'delayed_label_available_at_v2',
        'event_suspended_any_20_v2':'event_label_available_at_v2','event_new_st_20_v2':'event_label_available_at_v2',
        'event_delisted_before_exit_v2':'planned_label_available_at_v2'}
    if target not in targets:raise ValueError('未声明训练目标')
    if 'candidate' in target and not allow_price_assumptions:raise ValueError('价格情景目标需显式接受不可成交/公司行为假设')
    boundary=pd.Timestamp(validation_start)
    if boundary.tzinfo is None:boundary=boundary.tz_localize('Asia/Shanghai')
    return (frame.feature_available_at.lt(boundary)&frame.trade_date.lt(boundary.tz_localize(None).normalize())&
        frame[targets[target]].lt(boundary)&frame[target].notna()&frame.features_valid&frame.entry_candidate)


def feature_matrix_v2(frame):
    """明确白名单，不能把未来事件、退出状态、价格收益和回收字段送入XGBoost。"""
    return frame.loc[:,list(FEATURE_COLUMNS)].copy()
