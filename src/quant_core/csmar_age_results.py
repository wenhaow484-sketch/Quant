"""固定五组和八项差值的同日配对诊断、逐相位账户与只读发布。"""
from datetime import date
import hashlib
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .csmar_age_models import AgeInputs,attach,model_context
from .csmar_age_panel import NAMESPACE
from .csmar_financial import read
from .csmar_indicator_history import checkpoint,registered
from .csmar_indicator_pit import actual_release
from .csmar_indicator_study import block_mean
from .experiment_plan import ModelSpec
from .experiment_runner import key_bytes,read_month
from .experiment_samples import KEYS,named_matrix
from .lake import json_new,parquet_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference


def context(settings):
    reader,cfg,root,deps,_,_,masks=model_context(settings)
    ref=file_reference(settings,root/'manifest.json')
    models=reader.json(ref)
    if models['dependencies']!=deps or set(models['cells'])!=set(cfg['models']) or models['status']!='complete':
        raise ValueError('五组真实模型未全部发布')
    reports={}
    for cell in cfg['models']:
        receipt=reader.json(models['cells'][cell])
        rec=reader.json(receipt['experiment'])
        if (receipt['descriptor']['dependencies']!=deps or rec['feature_audit']!=deps['quality']
            or receipt['saved_model_predictions_checked']!=rec['prediction_rows']
            or cell=='A' and not receipt['exact_original_a']):
            raise ValueError('缺少模型来源、加载或A复现验收')
        for r in rec['outputs'].values():
            reader.file(r)
        reports[cell]=rec
    d=dict(models=ref,quality=deps['quality'],registration=deps['registration'],analysis=sha256(Path(__file__)))
    return reader,cfg,reports,masks,d,settings.reports/NAMESPACE/'comparison'/fingerprint(d)


def table(con,reader,model,key):
    return con.read_parquet(str(reader.file(model['outputs'][key+'.parquet']))).df()


def day_blocks(frame,metrics,bootstrap):
    """在原评估阶段内保留信号日顺序。跨年四月的其他日期占位，避免拼接成相邻交易日。"""
    rows=[]
    for stage,f in frame.sort_values('trade_date').groupby('stage'):
        spring=f.trade_date.dt.month.eq(4)
        sets=[('stage','all',f,None),('april','all',f,spring)]
        for year,g in f.groupby('decision_year'):
            sets.extend([('year',str(year),g,None),('year_april',str(year),g.loc[g.trade_date.dt.month.eq(4)],None)])
        for axis,period,g,mask in sets:
            values=g if mask is None else g.loc[mask]
            for name in metrics:
                x=g[name] if mask is None else g[name].where(mask)
                record=dict(stage=stage,axis=axis,period=period,metric=name,days=len(values),
                            valid_days=int(x.count()),value=x.mean(),candidates=int(values.candidates.sum()),
                            observed=int(values.labels_observed.sum()))
                paired=values.loc[values[name].notna()]
                bucket=name.removesuffix('_return')+'_observed' if name.endswith('_return') else 'labels_observed'
                for side in ('left','right'):
                    column=bucket+'_'+side if bucket+'_'+side in paired else bucket
                    if column in paired:
                        record['observations_'+side]=int(paired[column].sum())
                for width in bootstrap['blocks']:
                    a,b=block_mean(x,width,bootstrap['repeats'],bootstrap['seed'])
                    record.update({f'lo{width}':a,f'hi{width}':b})
                rows.append(record)
    return pd.DataFrame(rows)


def group_frame(frame,names):
    restored=frame.mask250.ne(frame.mask200)
    masks={'both_complete':frame.mask200.eq(15)&frame.mask250.eq(15),
           'restored_at_least_one':restored,'other_incomplete':frame.mask200.ne(15)&~restored,
           'became_complete':frame.mask200.ne(15)&frame.mask250.eq(15)}
    result=[]
    for group,mask in masks.items():
        for (stage,day),f in frame.loc[mask].groupby(['stage','trade_date']):
            known=f.loc[f.observed]
            cols=[*names,'label_open_post_20']
            rank=known[cols].rank().corr()['label_open_post_20'] if len(known)>=3 else {}
            for name in names:
                result.append(dict(group=group,stage=stage,trade_date=day,model=name,candidates=len(f),
                                   observed=len(known),mean_score=f[name].mean(),rank_ic=rank.get(name,np.nan)))
    return pd.DataFrame(result)


def group_months(con,bundle,reader,reports,masks):
    groups=[]
    for m in bundle.periods:
        pred='predictions_'+m+'.parquet'
        if pred not in reports['A']['outputs']:
            continue
        f=read_month(con,bundle,m,bundle.parts[m])
        f=f.loc[f.scorable&f.stage.isin(('validation','diagnostic')),KEYS+['stage','observed','label_open_post_20']]
        ages=con.read_parquet(masks[m]).project('stock_code,security_id,signal_day AS trade_date,mask200,mask250').df()
        f=f.merge(ages,on=KEYS,validate='one_to_one',sort=False,how='left')
        if f.mask200.isna().any():
            raise ValueError('解释组缺少原候选')
        for cell,model in reports.items():
            scores=con.read_parquet(str(reader.file(model['outputs'][pred]))).df()
            if not scores[KEYS+['stage']].equals(f[KEYS+['stage']].reset_index(drop=True)):
                raise ValueError('五组预测键、顺序或阶段不同')
            f[cell]=scores.score.to_numpy()
        groups.append(group_frame(f,list(reports)))
    return pd.concat(groups,ignore_index=True)


def training_replay(con,bundle,reader,reports,cfg,quality):
    """在比较发布前从两个已验收分区重新组合监督矩阵，核对五个实际拟合摘要。"""
    panels={age:reader.json(quality['dependencies'][name]) for age,name in [(200,'parent'),(250,'panel')]}
    cols=[s.split('.')[-1] for s in cfg['indicators']]
    h={k:hashlib.sha256() for k in reports}
    rows=0
    for month in bundle.periods:
        if month>bundle.plan.boundaries[1].strftime('%Y-%m'):
            break
        base=read_month(con,bundle,month,bundle.parts[month])
        use=base.stage.eq('train')&base.sample_reason.eq('supervised')
        if not use.any():
            continue
        n=int(use.sum());rows+=n
        key=key_bytes(base.loc[use]);frames={'A':base.loc[use]}
        for age,panel in panels.items():
            ref=reader.json(panel['months'][month])['outputs']['panel']
            fields=KEYS+['stage','feature_available_at','earliest_decision_at','price_volume_valid']+cols
            fin=con.read_parquet(str(reader.file(ref))).project(','.join(fields)).df()
            matched=attach(base,fin,cols,flags=True).loc[use.to_numpy()]
            frames['B_'+str(age)]=frames['C_'+str(age)]=matched
        for cell,m in reports.items():
            spec=ModelSpec(m['model_name'],tuple(m['feature_names']))
            x,y=named_matrix(frames[cell],spec,bundle.plan.label['name'])
            h[cell].update(key);h[cell].update(np.ascontiguousarray(x).tobytes());h[cell].update(y.tobytes())
    for k,digest in h.items():
        if digest.hexdigest()!=reports[k]['training_matrix_sha256'] or rows!=reports[k]['sample_counts']['train']['supervised']:
            raise ValueError('重新拼接的训练矩阵或标签发生变化 '+k)
    return pd.DataFrame([dict(model=k,rows=rows,sha256=v.hexdigest()) for k,v in h.items()])


def annual_update(settings,con):
    """四月公司年，取同一发行人目标年度年报的实际日期。该后验统计不参与特征。"""
    companies=con.execute("""SELECT DISTINCT security_id,stock_code,year(signal_day) AS signal_year,
        bool_or(mask250!=mask200) OVER (PARTITION BY security_id,year(signal_day)) any_recovery
        FROM masks WHERE month(signal_day)=4""").df()
    lib,_=registered(settings)
    with lib:
        reports=lib.con.execute("""SELECT Stkcd,Accper,Reptyp,Sctcd,Annodt,src_member,src_start FROM IAR_Rept
            WHERE Accper BETWEEN '2020-12-31' AND '2025-12-31' AND right(Accper,5)='12-31'""").df()
        schedule=lib.con.execute("""SELECT Stkcd,Accper,Sctcd,Actudt,src_member,src_start FROM IAR_Forecdt
            WHERE Accper BETWEEN '2020-12-31' AND '2025-12-31' AND right(Accper,5)='12-31'""").df()
        identities=set(lib.con.execute("""SELECT security_id,symbol FROM identity_map""").fetchall())
    def keyed(f):
        return {k:g.to_dict('records') for k,g in f.groupby(['Stkcd','Accper'])}
    a,b=keyed(reports),keyed(schedule)
    rows=[]
    for c in companies.itertuples(index=False):
        p=date(c.signal_year-1,12,31)
        symbol=c.stock_code[:6]
        key=(symbol,str(p))
        if (c.security_id,symbol) in identities:
            dt,reason,_=actual_release(p,{'SH':'1','SZ':'2'}[c.stock_code[-2:]],a.get(key,[]),b.get(key,[]))
        else:
            dt,reason=None,'ambiguous_identity'
        status=(reason or 'unknown') if reason or not dt else ('after_april30' if dt>date(c.signal_year,4,30) else 'by_april30')
        rows.append((c.signal_year,c.security_id,c.any_recovery,status))
    f=pd.DataFrame(rows,columns=['year','security_id','any_recovery','annual_actual_status'])
    return f.groupby(['year','any_recovery','annual_actual_status'],as_index=False).size()


def portfolio_tables(con,reader,reports,cfg,save):
    metrics=[]; lots_rows=[]; contributions=[]; holding_rows=[]; selection_rows=[]; all_picks=[]; intervals=[]
    age_fields='a.age,a.report_period,a.mask200,a.mask250'
    for cell,model in reports.items():
        phase=table(con,reader,model,'phase_metrics').assign(model=cell).sort_values('phase')
        if phase.phase.tolist()!=list(range(21)):
            raise ValueError('缺少相位')
        phase['mean_cash_weight']=1-phase.mean_invested_weight
        nav=table(con,reader,model,'nav').sort_values(['phase','date'])
        cash=model['backtest_contract']['initial_cash']
        nav['prior_equity']=nav.groupby('phase').equity.shift().fillna(cash)
        nav['cash_weight']=nav.cash/nav.equity
        nav['year']=nav.date.dt.year
        for season,days in [('year',nav),('april',nav.loc[nav.date.dt.month.eq(4)])]:
            sub=days.groupby(['year','phase']).agg(prior_equity=('prior_equity','first'),ending_equity=('equity','last'),
                costs=('costs','sum'),cash_weight=('cash_weight','mean'),max_lock=('locked_value','max'),sessions=('date','size'))
            sub['net_return']=sub.ending_equity/sub.prior_equity-1
            intervals.append(sub.reset_index().assign(season=season,model=cell))
        lots=table(con,reader,model,'trade_attribution')
        hold=table(con,reader,model,'holdings')
        picks=table(con,reader,model,'selections')
        picks=picks.loc[picks.model.eq(model['model_name'])].assign(model=cell)
        all_picks.append(picks)
        con.register('selected_rows',picks)
        selected=con.execute(f"""SELECT p.*,{age_fields} FROM selected_rows p LEFT JOIN masks a
            ON p.security_id=a.security_id AND p.trade_date=a.signal_day""").df()
        if len(selected)!=len(picks) or selected.mask250.isna().any():
            raise ValueError('Top4来源年龄缺失')
        selection_rows.append(selected)
        dates=lots[['phase','security_id','entry_date','signal_date']]
        h=hold.merge(dates,on=['phase','security_id','entry_date'],validate='many_to_one',how='left')
        if h.signal_date.isna().any():
            raise ValueError('缺少持仓入选日')
        con.register('held_rows',h)
        h=con.execute("""SELECT h.phase,h.date,h.value,a.age AS entry_signal_age,a.mask250 AS entry_mask250,
            d.age AS holding_day_age,d.mask250 AS holding_mask250 FROM held_rows h
            LEFT JOIN masks a ON h.security_id=a.security_id AND h.signal_date=a.signal_day
            LEFT JOIN masks d ON h.security_id=d.security_id AND h.date=d.signal_day""").df()
        if len(h)!=len(hold) or h.entry_mask250.isna().any():
            raise ValueError('持仓年龄关联改变分母')
        for role,age,bits in [('entry_signal','entry_signal_age','entry_mask250'),('holding_day','holding_day_age','holding_mask250')]:
            h['age_known']=h[age].notna()
            h['old']=h[age].between(201,250)
            h['old_with_value']=h.old & h[bits].gt(0)
            h['report_age']=h[age]
            h['old_value']=h.value.where(h.old_with_value,0.)
            h['value_today']=h.value
            g=h.groupby('phase',as_index=False).agg(holding_days=('phase','size'),age_known=('age_known','sum'),
                old_report=('old','sum'),old_with_value=('old_with_value','sum'),old_exposure=('old_value','sum'),
                total_exposure=('value_today','sum'),median_age=('report_age','median'),
                p90_age=('report_age',lambda v:v.quantile(.9)),maximum_age=('report_age','max'))
            holding_rows.append(g.assign(model=cell,age_at=role))
        lots['realized_net']=lots.net_pnl.where(lots.sale_date.notna(),0.)
        lots['terminal_net']=lots.net_pnl.where(lots.sale_date.isna(),0.)
        issuer=lots.groupby(['phase','security_id'],as_index=False).agg(net_pnl=('net_pnl','sum'),
            realized=('realized_net','sum'),terminal=('terminal_net','sum'),lots=('net_pnl','size'))
        contributions.append(issuer.assign(model=cell))
        last=nav.sort_values('date').groupby('phase').last()
        for ph,g in lots.groupby('phase'):
            issu=issuer.loc[issuer.phase.eq(ph),'net_pnl']
            pos=issu[issu>0];neg=issu[issu<0]
            re=g.realized_net.sum();op=g.terminal_net.sum()
            if abs(last.at[ph,'equity']-cash-re-op)>1e-6:
                raise ValueError('已实现及期末未实现损益未对账')
            lots_rows.append(dict(model=cell,phase=ph,realized=re,terminal=op,open_lots=int(g.sale_date.isna().sum()),
                gross=g.gross_pnl.sum(),cost=g.cost.sum(),net=g.net_pnl.sum(),ending_equity=last.at[ph,'equity'],
                worst_lot=g.net_pnl.min(),best_lot=g.net_pnl.max(),worst_issuer=issu.min(),best_issuer=issu.max(),
                top5_positive_share=pos.nlargest(5).sum()/pos.sum() if len(pos) else None,
                top5_negative_share=neg.nsmallest(5).sum()/neg.sum() if len(neg) else None))
        metrics.append(phase)
    selected=pd.concat(selection_rows)
    selected['old_report']=selected.age.between(201,250)
    selected['old_with_value']=selected.old_report & selected.mask250.gt(0)
    selected['old_complete']=selected.old_report & selected.mask250.eq(15)
    selected['used_extended_numeric']=selected.old_with_value & selected.model.eq('B_250')
    selected['used_extended_flag']=selected.old_with_value & selected.model.eq('C_250')
    selected['age_known']=selected.age.notna()
    selected['year']=selected.trade_date.dt.year
    selected['month']=selected.trade_date.dt.month
    save('selected_age',selected.groupby(['model','stage','year','month'],as_index=False).agg(
        selections=('rank','size'),age_known=('age_known','sum'),old_report=('old_report','sum'),
        old_with_value=('old_with_value','sum'),old_complete=('old_complete','sum'),median_age=('age','median'),
        used_extended_numeric=('used_extended_numeric','sum'),used_extended_flag=('used_extended_flag','sum')))
    save('selection_age_detail',selected)
    save('holdings_age',pd.concat(holding_rows))
    save('issuer_contributions',pd.concat(contributions))
    phase=pd.concat(metrics).merge(pd.DataFrame(lots_rows),on=['model','phase'],validate='one_to_one')
    save('accounts',phase)
    interval=pd.concat(intervals,ignore_index=True)
    save('account_intervals',interval)
    deltas=[]; interval_diff=[]; turnover=[]
    sel=pd.concat(all_picks)
    for l,r in cfg['comparisons']:
        ident=l+'-'+r
        left=phase.loc[phase.model.eq(l)].drop(columns='model').set_index('phase')
        right=phase.loc[phase.model.eq(r)].drop(columns='model').set_index('phase')
        deltas.append((left-right).reset_index().assign(comparison=ident))
        index=['year','season','phase','sessions']
        cols=['net_return','costs','cash_weight','max_lock']
        a=interval.loc[interval.model.eq(l)].set_index(index)[cols]
        b=interval.loc[interval.model.eq(r)].set_index(index)[cols]
        if not a.index.equals(b.index):
            raise ValueError('连续账户的分年或四月边界不同')
        interval_diff.append((a-b).reset_index().assign(comparison=ident))
        a=sel.loc[sel.model.eq(l),['stage','trade_date','security_id']]
        b=sel.loc[sel.model.eq(r),a.columns]
        joined=a.merge(b,on=list(a),how='outer',validate='one_to_one',indicator=True)
        joined['replaced']=joined._merge.eq('left_only')
        joined['shared']=joined._merge.eq('both')
        turnover.append(joined.groupby(['stage','trade_date'],as_index=False)[['replaced','shared']].sum().assign(comparison=ident))
    save('account_differences',pd.concat(deltas))
    save('account_interval_differences',pd.concat(interval_diff))
    save('top4_replacements',pd.concat(turnover))


def compare(settings):
    reader,cfg,models,masks,deps,root=context(settings)
    def produce(out):
        files={}
        def save(key,df):
            path=out/(key+'.parquet')
            parquet_new(df,path)
            files[key]=path
        with duckdb.connect(config={'threads':4}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.read_parquet(list(masks.values())).create_view('masks')
            metrics=cfg['evaluation']['metrics'];boot=cfg['evaluation']['uncertainty']
            dailies={};summaries=[];delta_days=[]
            for cell,m in models.items():
                f=table(con,reader,m,'daily_metrics')
                f=f.loc[f.model.eq(m['model_name'])].sort_values(['stage','trade_date']).reset_index(drop=True)
                dailies[cell]=f
                summaries.append(day_blocks(f,metrics,boot).assign(model=cell))
            for l,r in cfg['comparisons']:
                a,b=dailies[l],dailies[r]
                keys=['stage','trade_date','decision_year','candidates','labels_observed']
                if not a[keys].equals(b[keys]):
                    raise ValueError('配对评价日或标签分母变化')
                delta=a[keys].copy()
                delta[metrics]=a[metrics]-b[metrics]
                for name in ['top4',*(f'q{i}' for i in range(1,6))]:
                    for count in ('selected','observed'):
                        col=name+'_'+count
                        delta[col+'_left']=a[col]
                        delta[col+'_right']=b[col]
                delta_days.append(delta.assign(comparison=l+'-'+r))
                summaries.append(day_blocks(delta,metrics,boot).assign(model=l+'-'+r))
            save('models',pd.concat(summaries,ignore_index=True))
            save('paired_days',pd.concat(delta_days,ignore_index=True))
            save('daily_models',pd.concat([f.assign(model=k) for k,f in dailies.items()]))
            bundle=AgeInputs(settings,reader.json(deps['registration']))
            save('training_matrix_replay',training_replay(con,bundle,reader,models,cfg,reader.json(deps['quality'])))
            sub=group_months(con,bundle,reader,models,masks)
            save('subgroup_days',sub)
            dif=[]
            idx=['stage','trade_date','group','candidates','observed']
            for l,r in cfg['comparisons']:
                a=sub.loc[sub.model.eq(l)].set_index(idx);b=sub.loc[sub.model.eq(r)].set_index(idx)
                if not a.index.equals(b.index):
                    raise ValueError('辅助分组不同')
                dif.append((a[['rank_ic','mean_score']]-b[['rank_ic','mean_score']]).reset_index().assign(comparison=l+'-'+r))
            save('subgroup_differences',pd.concat(dif))
            save('annual_timing',annual_update(settings,con))
            portfolio_tables(con,reader,models,cfg,save)
        return files,dict(models=len(models),comparisons=len(cfg['comparisons']),phases=21,
                          predictions_per_model=models['A']['prediction_rows'])
    with exclusive_file_lock(settings.state/(NAMESPACE+'-comparison.lock')):
        checkpoint(settings,reader,root,deps,produce)
    return root/'manifest.json'


def review(settings,args):
    if args.command=='compare':
        return compare(settings)
    reader,cfg,_,_,deps,root=context(settings)
    path=root/'manifest.json'
    result=reader.json(file_reference(settings,path))
    if result['dependencies']!=deps or result['statistics']['models']!=len(cfg['models']):
        raise ValueError('比较版本未完成')
    for ref in result['outputs'].values():
        reader.file(ref)
    from .csmar_age_read import RELEASE
    publication=read(RELEASE)
    expected={k:deps[k] for k in ('registration','models','quality')}
    expected.update(comparison=file_reference(settings,path),panel=reader.json(deps['quality'])['dependencies']['panel'])
    if publication['status']!='complete' or any(publication[k]!=v for k,v in expected.items()):
        raise ValueError('本地核验对象与签入发布版本不同')
    return dict(comparison=expected['comparison'],statistics=result['statistics'],verified=len(reader.inputs))
