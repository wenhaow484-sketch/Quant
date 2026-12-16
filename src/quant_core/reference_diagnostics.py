"""只读M0—M3指数参照及市值暴露；不回写预测、排名或组合。"""
import json
from pathlib import Path
import time
import uuid

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .experiment_inputs import json_values
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .reference_build import read_reference
from .reference_quality import check_keys, left_join_preserving
from .replay_inputs import FrozenReader


CAP_FIELDS = ['total_cap_a_quote_cny', 'a_share_cap_cny', 'circulating_a_cap_cny']


def cap_statistics(frame, *, model, group, day, phase=None):
    row = dict(model=model, group=group, date=day, phase=phase, rows=len(frame),
        unknown_rows=int(frame.total_cap_a_quote_cny.isna().sum()),
        unknown_fraction=float(frame.total_cap_a_quote_cny.isna().mean()),
        industry_unknown_rows=len(frame))
    for field in CAP_FIELDS:
        valid = frame[field].dropna()
        for q in (.1, .5, .9):
            row[field+'_p'+str(int(q*100))] = float(valid.quantile(q)) if len(valid) else None
    if 'value' in frame:
        total = frame.value.sum()
        row['unknown_value_fraction'] = float(frame.loc[frame.total_cap_a_quote_cny.isna(), 'value'].sum()/total) if total else None
        for field in CAP_FIELDS:
            valid = frame[field].notna()
            weight = frame.loc[valid, 'value'].sum()
            row[field+'_value_weighted_mean'] = float((frame.loc[valid,field]*frame.loc[valid,'value']).sum()/weight) if weight else None
    return row


def benchmark_comparison(nav, indices):
    """统一到首日开盘→末日收盘；指数无成本/再投资，不是可交易ETF超额收益。"""
    rows, paths = [], []
    for code, bars in indices.groupby('index_code'):
        bars = bars.sort_values('trade_date').set_index('trade_date')
        for (model, phase), curve in nav.groupby(['strategy', 'phase']):
            curve = curve.sort_values('date').reset_index(drop=True)
            first, last = curve.date.iloc[0], curve.date.iloc[-1]
            index = bars.reindex(curve.date)
            if index.close.isna().any() or not len(index):
                raise ValueError('指数与组合估值日期未完全对齐')
            base = index.open.iloc[0]
            benchmark = index.close.to_numpy()/base
            strategy = curve.equity.to_numpy()/1_000_000
            rows.append(dict(model=model, phase=int(phase), index_code=code, first=str(first.date()), last=str(last.date()),
                days=len(curve), strategy_net_return=strategy[-1]-1, index_price_return=benchmark[-1]-1,
                return_difference_pp=(strategy[-1]-benchmark[-1])*100,
                strategy_mdd=float(np.min(strategy/np.maximum.accumulate(np.r_[1.,strategy])[1:]-1)),
                index_mdd=float(np.min(benchmark/np.maximum.accumulate(np.r_[1.,benchmark])[1:]-1))))
            if phase == 0:
                paths.append(pd.DataFrame(dict(date=curve.date, model=model,index_code=code,
                    strategy_net_nav=strategy,index_price_nav=benchmark)))
    return pd.DataFrame(rows), pd.concat(paths,ignore_index=True)


def diagnose(settings, dataset_reference, *, peak_memory=lambda:None, progress=print):
    started=time.monotonic()
    reader=FrozenReader(settings)
    dataset=read_reference(settings,dataset_reference,reader=reader)
    source=json.loads((PROJECT_ROOT/'docs/price_volume_experiment_summary.json').read_text(encoding='utf-8'))
    experiments=[reader.json(ref) for ref in source['experiment_references']]
    if len(experiments)!=4 or len({m['plan_hash'] for m in experiments})!=1 or any(m.get('status')!='complete' for m in experiments):
        raise ValueError('需要同一方案下的四组已发布结果')
    if any(fingerprint(m['configuration']) != m['plan_hash'] for m in experiments):
        raise ValueError('冻结模型配置哈希冲突')
    directory=settings.reports/'research_reference_v1'/('diagnostic-'+uuid.uuid4().hex)
    directory.mkdir(parents=True,exist_ok=False)
    # 评价定义在读新参照诊断前保存；不使用收益或未来标签选择高分组。
    design=dict(kind='reference_diagnostic_design_v1',models=['M0','M1','M2','M3'],stage='diagnostic',
        high_score_group='raw_score_average_percentile_rank >= 0.8, ties retained',
        candidate_clock='signal_date', holdings_clock='valuation_date', phases=list(range(21)),
        benchmark_clock='first_nav_date_open_to_last_nav_date_close',
        industry='not_assessable_100_percent_unknown', cap_use='retrospective_only',
        dataset=dataset_reference, experiments=source['experiment_references'])
    json_new(directory/'design.json',design)
    rows,navs,join_checks=[],[],[]
    common_keys={}
    with duckdb.connect(config={'threads':2,'memory_limit':'768MB'}) as con:
        for model,experiment in zip(design['models'],experiments):
            for name,ref in sorted(experiment['outputs'].items()):
                if not name.startswith('predictions_'):
                    continue
                period=name.removeprefix('predictions_').removesuffix('.parquet')
                predictions=con.execute("SELECT security_id,stock_code,trade_date,score FROM read_parquet(?) WHERE stage='diagnostic' ORDER BY trade_date,security_id",[str(reader.file(ref))]).df()
                if predictions.empty: continue
                capref=dataset['outputs']['capital_'+period]
                caps=con.execute('SELECT security_id,trade_date,'+','.join(CAP_FIELDS)+' FROM read_parquet(?)',[str(reader.file(capref))]).df()
                keys=['security_id','trade_date']
                before=fingerprint(predictions[keys].astype(str).values.tolist())
                if period in common_keys and common_keys[period]!=before:
                    raise ValueError('四模型候选池不一致')
                common_keys[period]=before
                joined=left_join_preserving(predictions,caps,keys)
                join_checks.append(dict(model=model,period=period,before=len(predictions),after=len(joined),key_hash=before))
                for day,group in joined.groupby('trade_date',sort=True):
                    high=group.loc[group.score.rank(method='average',pct=True).ge(.8)]
                    rows.append(cap_statistics(high,model=model,group='high_score_q5',day=day))
                    if model=='M0':rows.append(cap_statistics(group,model='common_pool',group='all_candidates',day=day))
            holdings=con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(experiment['outputs']['holdings.parquet']))]).df()
            nav=con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(experiment['outputs']['nav.parquet']))]).df()
            if set(nav.phase)!=set(range(21)) or set(nav.scenario)!= {'base'}:
                raise ValueError('组合相位/成本场景不符')
            navs.append(nav)
            check_keys(holdings,['phase','date','security_id'])
            for period,part in holdings.groupby(holdings.date.dt.strftime('%Y-%m')):
                capref=dataset['outputs']['capital_'+period]
                caps=con.execute('SELECT security_id,trade_date AS date,'+','.join(CAP_FIELDS)+' FROM read_parquet(?)',[str(reader.file(capref))]).df()
                check_keys(caps,['security_id','date'])
                joined=part.merge(caps,on=['security_id','date'],how='left',validate='many_to_one',sort=False)
                if len(joined)!=len(part):raise ValueError('持仓连接改变分母')
                join_checks.append(dict(model=model,period=period,group='holdings',before=len(part),after=len(joined)))
                for (phase,day),group in joined.groupby(['phase','date']):
                    rows.append(cap_statistics(group,model=model,group='actual_holdings',day=day,phase=int(phase)))
            progress('diagnosed '+model)
        indices=pd.concat([con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(ref))]).df()
            for name,ref in dataset['outputs'].items() if name.startswith('indices_')],ignore_index=True)
    comparison,paths=benchmark_comparison(pd.concat(navs,ignore_index=True),indices)
    daily=pd.DataFrame(rows)
    pool=daily[daily.group.eq('all_candidates')][['date',*[f+'_p50' for f in CAP_FIELDS]]]
    check_keys(pool,['date'])
    daily=daily.merge(pool,on='date',how='left',validate='many_to_one',suffixes=('', '_pool'))
    for field in CAP_FIELDS:
        daily[field+'_median_ratio_to_same_day_pool']=daily[field+'_p50']/daily[field+'_p50_pool']
    records=[]
    # 先交易日/相位聚合；这些描述统计没有独立样本或显著性含义。
    for (model,group),part in daily.groupby(['model','group']):
        for label,section in [('all',part),*[(str(y),x) for y,x in part.groupby(part.date.dt.year)]]:
            keys=['date']
            numbers=section.select_dtypes(include='number').columns.drop(['phase'],errors='ignore')
            dates_mean=section.groupby(keys)[numbers].mean()
            record=dict(model=model,group=group,period=label,dates=len(dates_mean),
                security_phase_day_rows=int(section.rows.sum()),unknown_rows=int(section.unknown_rows.sum()),
                days_without_same_day_candidate_reference=int(section.loc[section.total_cap_a_quote_cny_p50_pool.isna(),'date'].nunique()))
            for field in ['unknown_fraction',*[x+'_p50' for x in CAP_FIELDS], 'unknown_value_fraction',
                          *[x+'_median_ratio_to_same_day_pool' for x in CAP_FIELDS]]:
                if field in dates_mean:record[field+'_daily_mean']=float(dates_mean[field].mean())
            records.append(record)
    outputs={}
    for name,frame in [('daily_exposures',daily),('exposure_summary',pd.DataFrame(records)),('index_comparisons',comparison),('main_phase_paths',paths)]:
        p=directory/(name+'.parquet');parquet_new(frame,p);outputs[name]=file_reference(settings,p)
    reader.confirm_unchanged()
    report=dict(schema_version=1,kind='research_reference_diagnostic_v1',status='complete',research_ready=False,
        source_sha256=sha256(Path(__file__)),
        design=design,outputs=outputs,join_checks=join_checks,exposure_summary=records,
        benchmark_summary=comparison.groupby(['model','index_code'])[['strategy_net_return','index_price_return','return_difference_pp']].median().reset_index().to_dict('records'),
        industry=dict(status='UNVERIFIED',conclusion='暂不可判断历史行业暴露',unknown_fraction=1.),
        protection=dict(inputs=list(reader.inputs.values()),used_inputs_unchanged=True,training_calls=0,backtest_calls=0,pandadata_requests=0),
        resources=dict(elapsed_seconds=time.monotonic()-started,peak_working_set_bytes=peak_memory(),
            input_bytes=sum(p.stat().st_size for p in reader.inputs),output_bytes=sum((settings.warehouse/r['path']).stat().st_size for r in outputs.values())),
        limitations=['价格指数不含红利再投资和交易成本；收益差不是可执行ETF超额收益',
            '总股本按A股报价估值是代理口径；同时提供A股总市值和流通A股市值',
            '股本采集时间晚于研究期，未证明历史PIT，不用于重新选股或中性化',
            '持仓统计以有持仓的相位日为条件；同日预测候选缺失的末日保留持仓，候选相对值为NULL',
            '21相位与重叠持仓不是独立实验；只作描述性诊断'])
    json_new(directory/'diagnostic.json',json_values(report))
    return file_reference(settings,directory/'diagnostic.json')
