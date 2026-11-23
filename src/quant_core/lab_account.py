"""Replay a whole candidate population with the selected cash, fee calendar and holding rules."""
from dataclasses import replace

import duckdb
import numpy as np
import pandas as pd

from .contract_replay import independent_accounts
from .experiment_runner import assert_m0_portfolio
from .experiment_samples import KEYS
from .lab_data import save_frame
from .lab_spec import contract, fee_calendar
from .lab_benchmark import evaluate_benchmark
from .replay_inputs import load_execution_bars
from .top4_attribution import reconcile
from .top4_portfolio import simulate, portfolio_metrics
from .top4_ranking import rank_candidates

ORDER_COLUMNS={'date':'datetime64[ns]','signal_date':'datetime64[ns]','due_date':'datetime64[ns]',
    'security_id':'str','stock_code':'str','side':'str','status':'str','ordinary_open':'float64','post_open':'float64',
    'units':'float64','gross':'float64','fee':'float64','slippage':'float64','cash_after':'float64','rank':'float64',
    'buy_cap':'float64','side_limit':'float64'}
HOLD_COLUMNS={'date':'datetime64[ns]','security_id':'str','stock_code':'str','entry_date':'datetime64[ns]',
    'due_date':'datetime64[ns]','mark_date':'datetime64[ns]','value':'float64','stale':'bool','overdue':'bool',
    'entry_units':'float64','entry_post':'float64','entry_basis':'float64'}


def normalize_ledger(frame, columns):
    """Keep absent fills as NaN while stabilizing numeric columns across phases."""
    for column, dtype in columns.items():
        if frame.empty:
            frame[column]=pd.Series(dtype=dtype)
        elif dtype=='float64':
            # 未成交订单的 None 不是零成交金额；仅固定类型，不改变交易状态或金额。
            frame[column]=pd.to_numeric(frame[column],errors='raise').astype('float64')
    return frame


def selected_days(data,model,signal_days,cfg,progress,p):
    chunks, diagnostics, coverage = [], [], []
    cutoff = pd.Timestamp(p['stop']) + pd.Timedelta(days=1)
    factors = model.get('factors') or ['mom_5','mom_10','mom_20']
    spec = p | dict(factors=factors,release=model.get('release',p['release']),horizon=model['horizon'],
                    candidate_policy=model.get('candidate_policy','frozen_momentum'))
    by_month=signal_days.to_series().groupby(signal_days.strftime('%Y-%m'))
    with duckdb.connect() as con:
        for month,days in by_month:
            parts=model['parts'].get(month,[])
            if not parts:
                raise ValueError('预测未覆盖首个或所选信号月 '+month)
            paths=[str(data.reader.file(ref)) for ref in parts]
            pool=data.monthly(month,spec,include_entry_pool=True)
            pool=pool.loc[pool.trade_date.isin(days)]
            base=pool.loc[pool.scorable]
            daily=pool.groupby('trade_date')
            scored=base.groupby('trade_date')
            for factor in factors:
                counts=daily.size().rename('entry_candidates').to_frame()
                counts['entry_factor_valid']=daily[factor].count()
                counts['scored_candidates']=scored.size().reindex(counts.index,fill_value=0)
                counts['scored_factor_valid']=scored[factor].count().reindex(counts.index,fill_value=0)
                coverage.append(counts.reset_index().assign(factor=factor))
            frame=con.execute('''SELECT trade_date,security_id,stock_code,score FROM read_parquet(?)
                WHERE trade_date BETWEEN ? AND ?''',[paths,days.iloc[0],days.iloc[-1]]).df()
            if frame.duplicated(KEYS).any() or not pd.MultiIndex.from_frame(base[KEYS]).sort_values().equals(
                    pd.MultiIndex.from_frame(frame[KEYS]).sort_values()):
                raise ValueError('预测与该月完整可预测候选不匹配 '+month)
            frame=frame.merge(base[KEYS+['target','maturity','decision']],on=KEYS,validate='one_to_one')
            for day,g in frame.groupby('trade_date'):
                r=rank_candidates(g.rename(columns={'score':'xgb'}),'xgb',cfg)
                chunks.append(r.head(cfg.max_positions)[KEYS+['rank','score']])
                # 报价和到期时钟仅在固定名次后读取，不参与筛选或订单构造。
                labels=g.loc[r.index,'target'].where(g.loc[r.index,'maturity'].lt(cutoff))
                known=labels.notna()
                values=labels.loc[known]
                scores=r.loc[known,'score']
                top=labels.iloc[:cfg.max_positions]
                diagnostics.append(dict(signal_date=day,date=g.decision.iloc[0].normalize(),candidates=len(g),
                    pairs=int(known.sum()),rank_ic=(scores.rank().corr(values.rank())
                    if len(values)>=3 and scores.nunique()>1 and values.nunique()>1 else np.nan),
                    top_selected=len(top),top_observed=int(top.count()),top_quote=top.mean()))
            progress('核对预测并取前 '+str(cfg.max_positions)+' 名 · '+month)
    if not chunks:
        raise ValueError('回测期没有可预测证券')
    return pd.concat(chunks,ignore_index=True),pd.DataFrame(diagnostics),pd.concat(coverage,ignore_index=True)


def account_run(data,p,model,out,progress,*,ranked=None):
    cfg=replace(contract(p,model['horizon']),phase=max(0,p['phase']))
    days=data.dates(p['start'],p['stop'])
    i=data.calendar.get_loc(days[0])
    if i==0:
        raise ValueError('首个开盘日前缺少信号')
    prior=data.calendar[i-1]
    signal_days=data.calendar[i-1:i-1+len(days)]
    if ranked is None:
        picks,ranking,coverage=selected_days(data,model,signal_days,cfg,progress,p)
    else:
        picks,ranking,coverage=ranked
        if (not pd.DatetimeIndex(sorted(picks.trade_date.unique())).equals(signal_days)
                or picks.duplicated(['trade_date','security_id']).any()
                or not picks.groupby('trade_date')['rank'].apply(
                    lambda r: sorted(r.tolist())==list(range(1,len(r)+1)) and len(r)<=cfg.max_positions).all()):
            raise ValueError('外部排名必须逐信号日覆盖、身份唯一且名次连续')
    rate=fee_calendar(p,data.sessions)
    bars,retired,scope=load_execution_bars(data.reader,data.history,data.baseline['partitions'],data.calendar,
        set(picks.security_id),prior,days[-1],lambda m:progress('核验执行行情 · '+m['period']))
    signals={}
    for d,g in picks.groupby('trade_date'):
        signals[d]=[]
        for row in g.itertuples():
            bar=bars.get(d,{}).get(row.security_id)
            if bar is None or bar.stock_code!=row.stock_code:
                raise ValueError('信号缺少已核验的收盘行情')
            signals[d].append((row.rank,row.security_id,row.stock_code,bar.close))
    phases=list(range(cfg.rebalance_interval)) if p['phase']==-1 else [p['phase']]
    name=model['name']
    metrics=[]
    tables=[[],[],[]]
    exposures=[]
    schedule=data.calendar[i:]
    for phase in phases:
        c=replace(cfg,phase=phase)
        frames=simulate(days,prior,bars,signals,name,phase,c.scenario,retired,contract=c,execution_on=rate,
                        schedule_calendar=schedule,exposures=exposures)
        for frame,columns in zip(frames[1:],(ORDER_COLUMNS,HOLD_COLUMNS)):
            normalize_ledger(frame,columns)
        for dest,frame in zip(tables,frames):
            dest.append(frame)
        nav,orders,_=frames
        m=portfolio_metrics(nav,orders,c.initial_cash)
        m.pop('attempts')
        m.update(phase=phase,model=name,empty_days=int(nav.positions.eq(0).sum()))
        metrics.append(m)
        progress(f'模拟账户 · 起点 {phase} / {phases[-1]}')
    frames=[pd.concat(parts,ignore_index=True) for parts in tables]
    facts=data.reader.json(data.comparison['facts'])['facts']
    official={f['stock_code']:pd.Timestamp(f['date']) for f in facts if f['kind']=='delisted'}
    checks=independent_accounts(*frames,bars,schedule,cfg,execution_on=rate)
    if frames[1].status.eq('simulated').any():
        # 以账户金额精度对账，大额账户的浮点舍入允许误差最多半分。
        tolerance=max(1e-6,min(.005,64*np.spacing(max(cfg.initial_cash,float(frames[0].equity.max())))))
        _,_,_,checks['cash_errors']=reconcile(*frames,official,initial_cash=cfg.initial_cash,tolerance=tolerance)
    else:
        if not frames[0].equity.eq(cfg.initial_cash).all() or not frames[0].cash.eq(cfg.initial_cash).all():
            raise ValueError('空仓账本的现金或权益错误')
    baseline=(model.get('frozen_cell')=='M0' and cfg==data.plan.backtest and not p['segments'] and
              days[0]==pd.Timestamp('2025-01-02') and days[-1]==pd.Timestamp(data.plan.dates['data_end'])
              and phases==list(data.plan.phases))
    if baseline:
        assert_m0_portfolio(data,frames)
        checks['matches_frozen_m0_all_phases']=True
    results={}
    for key,frame in zip(('nav','orders','holdings','phase_metrics','picks'),[*frames,pd.DataFrame(metrics),picks]):
        results[key]=save_frame(data.settings,out,key,frame)
    terminal=frames[2].loc[frames[2].date.eq(days[-1])].copy()
    end_bars=bars.get(days[-1],{})
    terminal['suspended']=pd.array([end_bars[k].is_suspended if k in end_bars else None
                                    for k in terminal.security_id],dtype='boolean')
    terminal['not_yet_due']=~terminal.overdue
    failures=frames[1].loc[frames[1].date.eq(days[-1]) & frames[1].side.eq('sell'),
                           ['phase','security_id','status']].rename(columns={'status':'exit_status'})
    terminal=terminal.merge(failures,on=['phase','security_id'],how='left',validate='one_to_one')
    for key,frame in [('ranking',ranking),('candidate_coverage',coverage),('terminal_holdings',terminal)]:
        results[key]=save_frame(data.settings,out,key,frame)
    progress('计算逐相位基准超额')
    benchmark=evaluate_benchmark(data,p,frames[0],out,exposures=pd.DataFrame(exposures),orders=frames[1])
    return dict(outputs=results,model=name,phases=phases,contract=cfg.record(),segments=p['segments'],
                stamp_policy=p.get('stamp_policy','custom'),benchmark=benchmark,
                checks=checks,scope=scope,start=days[0].date().isoformat(),end=days[-1].date().isoformat())
