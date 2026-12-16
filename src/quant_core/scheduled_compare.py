"""预注册四格的配对统计、连续账户区间统计及价格指数参照。"""
from pathlib import Path
import tempfile
import time

import duckdb
import numpy as np
import pandas as pd

from .experiment_evaluation import summarize_prediction_days
from .experiment_inputs import json_values, read_experiment
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.artifacts import file_reference
from .reference_build import read_reference
from .reference_diagnostics import benchmark_comparison
from .top4_portfolio import portfolio_metrics
from .top4_research import paired_uncertainty


def paired_day_difference(daily, left, right):
    parts = [daily.loc[daily.model.eq(cell)].sort_values('trade_date').set_index('trade_date') for cell in (left, right)]
    pd.testing.assert_index_equal(parts[0].index, parts[1].index)
    if not parts[0][['candidates','labels_observed','entry_date']].equals(parts[1][['candidates','labels_observed','entry_date']]):
        raise ValueError('配对日期、候选或可观察标签分母不同')
    return parts[0][['ic','rank_ic','top4_return']]-parts[1][['ic','rank_ic','top4_return']]


def compare_scheduled(bundle, registration, references, *, peak_memory=lambda: None, publication_revision=None):
    from .scheduled_runner import SCHEDULED_FILES
    if len(references) != 1:
        raise ValueError('季度对照需要一个完整四格发布清单')
    started = time.monotonic()
    source = read_experiment(bundle.settings, references[0], reader=bundle.reader)
    if source['kind'] != 'scheduled_experiment_v1' or source['plan_hash'] != bundle.plan.plan_hash:
        raise ValueError('不是本预注册方案的完整季度实验')
    cells = [m.name+'_'+p for m in bundle.plan.models for p in bundle.plan.training_schedule['policies']]
    if source['cells'] != cells or len({x['candidate_keys_sha256'] for x in source['summary'].values()}) != 1:
        raise ValueError('四格不完整或候选键不同')
    implementation = implementation_record(SCHEDULED_FILES)
    revision_record = comparison_source_revision(bundle, source, implementation, publication_revision)
    frames = {name: [] for name in ('daily_metrics','tie_audit','phase_metrics','nav','orders','trade_attribution','blocked_sales')}
    reference = read_reference(bundle.settings, bundle.plan.references['reference_dataset'], reader=bundle.reader)
    with duckdb.connect(config={'threads': 2, 'memory_limit': '768MB'}) as con:
        for cell in cells:
            for name in frames:
                ref = source['outputs'][cell+'/'+name+'.parquet']
                frame = con.execute('SELECT * FROM read_parquet(?)', [str(bundle.reader.file(ref))]).df()
                frame['model'] = cell
                frames[name].append(frame)
        indices = pd.concat([con.execute('SELECT * FROM read_parquet(?)', [str(bundle.reader.file(ref))]).df()
            for name, ref in reference['outputs'].items() if name.startswith('indices_')], ignore_index=True)
    frames = {name: pd.concat(parts, ignore_index=True) for name, parts in frames.items()}
    daily = frames['daily_metrics']
    daily['quarter'] = pd.to_datetime(daily.entry_date).dt.to_period('Q').astype(str)
    periods, ties, summaries = [], [], []
    for cell, days in daily.groupby('model', sort=False):
        for grouping in ('quarter', 'decision_year'):
            for period, part in days.groupby(grouping):
                s = summarize_prediction_days(part)
                periods.append(dict(model=cell, grouping=grouping, period=str(period), days=s['days'],
                    candidates=s['candidates'], labels_observed=s['labels_observed'], label_unobserved_rate=s['label_unobserved_rate'],
                    ic=s['ic']['mean'], rank_ic=s['rank_ic']['mean'], ic_dates=s['ic']['valid_dates'], rank_ic_dates=s['rank_ic']['valid_dates'],
                    **{f'top{n}_quote':s[f'top{n}']['daily_equal_weight_quote_mean'] for n in (4,10,20,50)}))
        t = frames['tie_audit'].loc[frames['tie_audit'].model.eq(cell)]
        ties.append(dict(model=cell, days=len(t), boundary_tie_days=int(t.boundary_tie_crosses.sum()),
            boundary_tie_seats=int(t.boundary_slots.sum()), largest_boundary_tie=int(t.boundary_tie_size.max()),
            median_distinct_scores=float(t.distinct_scores.median())))
        p = frames['phase_metrics'].loc[frames['phase_metrics'].model.eq(cell)]
        row = dict(model=cell, phases=len(p), positive_phases=int(p.total_return.gt(0).sum()),
            phase0_return=float(p.loc[p.phase.eq(0),'total_return'].iloc[0]), ic=float(days.ic.mean()),
            rank_ic=float(days.rank_ic.mean()), top4_quote=float(days.top4_return.mean()), valid_dates=int(days.rank_ic.notna().sum()))
        for key in ('total_return','max_drawdown','costs','turnover','mean_invested_weight','last_locked_value','delayed_sales'):
            for q, label in ((0,'min'),(.25,'p25'),(.5,'median'),(.75,'p75'),(1,'max')):
                row[key+'_'+label] = float(p[key].quantile(q))
        summaries.append(row)
    account_periods, loss_rows, largest = [], [], []
    for (cell, phase), nav in frames['nav'].groupby(['model','phase']):
        nav = nav.sort_values('date').reset_index(drop=True)
        orders = frames['orders'].loc[frames['orders'].model.eq(cell)&frames['orders'].phase.eq(phase)]
        for frequency in ('Q','Y'):
            for period, part in nav.groupby(nav.date.dt.to_period(frequency)):
                previous = bundle.plan.backtest.initial_cash if part.index[0] == 0 else nav.equity.iloc[part.index[0]-1]
                actions = orders.loc[orders.date.ge(part.date.iloc[0])&orders.date.le(part.date.iloc[-1])]
                stats = portfolio_metrics(part, actions, previous)
                stats.pop('attempts')
                account_periods.append(dict(model=cell, phase=int(phase), frequency=frequency, period=str(period),
                    starting_equity=float(previous), first=str(part.date.iloc[0].date()), last=str(part.date.iloc[-1].date()), **stats))
        lots = frames['trade_attribution'].loc[lambda f: f.model.eq(cell)&f.phase.eq(phase)]
        losses = lots.loc[lots.net_pnl.lt(0)].sort_values('net_pnl')
        total = -losses.net_pnl.sum()
        loss_rows.append(dict(model=cell, phase=int(phase), losing_lots=len(losses), gross_negative_net_pnl=float(total),
            top5_loss_share=float(-losses.head(5).net_pnl.sum()/total) if total else 0.))
        if phase == 0:
            largest.append(lots.nsmallest(10, 'net_pnl'))
    contrasts, uncertainty, paired_rows, account_deltas = {}, {}, [], []
    for left, right in bundle.plan.evaluation['pairs']:
        name = left+' - '+right
        contrasts[name] = paired_day_difference(daily, left, right)
        a, b = [frames['phase_metrics'].loc[lambda f: f.model.eq(c)].set_index('phase') for c in (left,right)]
        pd.testing.assert_index_equal(a.index, b.index)
        keys = ['total_return','max_drawdown','costs','turnover','mean_invested_weight','last_locked_value']
        account_deltas.append((a[keys]-b[keys]).reset_index().assign(comparison=name))
    interaction = 'volatility_increment_expanding_minus_static'
    contrasts[interaction] = (contrasts['M1_expanding_quarterly - M0_expanding_quarterly']
        - contrasts['M1_static - M0_static'])
    a, b = [account_deltas[i].set_index('phase').drop(columns='comparison') for i in (1,0)]
    account_deltas.append((a-b).reset_index().assign(comparison=interaction))
    entry_quarters = daily.loc[daily.model.eq(cells[0])].set_index('trade_date').quarter
    for name, diff in contrasts.items():
        paired = pd.concat([diff.add_prefix('xgb_'), diff.mul(0).add_prefix('reversal_')], axis=1).reset_index()
        uncertainty[name] = paired_uncertainty(paired, bundle.calendar) if len(paired) >= 42 else dict(status='UNVERIFIED',reason='fewer_than_42_dates')
        grouped = diff.assign(quarter=entry_quarters)
        for quarter, part in [('all',grouped), *list(grouped.groupby('quarter'))]:
            paired_rows.append(dict(comparison=name, quarter=quarter,
                **{key+'_mean':float(part[key].mean()) for key in ('ic','rank_ic','top4_return')},
                **{key+'_dates':int(part[key].notna().sum()) for key in ('ic','rank_ic','top4_return')}))
    index_comparisons, index_paths = benchmark_comparison(frames['nav'], indices)
    root = bundle.settings.warehouse/'models'/bundle.plan.output['namespace']/bundle.plan.plan_hash/'comparisons'
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='comparison-', dir=root))
    tables = dict(model_comparison=pd.DataFrame(summaries), prediction_periods=pd.DataFrame(periods), tie_summary=pd.DataFrame(ties),
        phase_metrics=frames['phase_metrics'], account_periods=pd.DataFrame(account_periods),
        daily_metrics=daily, paired_day_differences=pd.DataFrame(paired_rows), portfolio_deltas=pd.concat(account_deltas,ignore_index=True),
        loss_concentration=pd.DataFrame(loss_rows), largest_phase0_losses=pd.concat(largest,ignore_index=True),
        order_outcomes=frames['orders'].groupby(['model','phase','side','status'],dropna=False).size().reset_index(name='attempts'),
        index_comparisons=index_comparisons, main_phase_index_paths=index_paths)
    outputs = {}
    for name, frame in tables.items():
        path = directory/(name+'.parquet')
        parquet_new(frame,path)
        outputs[path.name] = file_reference(bundle.settings,path)
    json_new(directory/'paired_uncertainty.json',json_values(uncertainty))
    outputs['paired_uncertainty.json'] = file_reference(bundle.settings,directory/'paired_uncertainty.json')
    bundle.check_protection()
    if implementation_record(SCHEDULED_FILES)['files_sha256'] != implementation['files_sha256']:
        raise ValueError('比较期间实现变化')
    report = dict(schema_version=2,kind='scheduled_comparison_v1',status='complete',research_ready=False,
        experiment_id=directory.name,configuration=bundle.plan.record(),plan_hash=bundle.plan.plan_hash,registration=registration,
        experiment=references[0],reference_dataset=bundle.plan.references['reference_dataset'],outputs=outputs,
        summary=summaries,paired_summary=paired_rows,validation=dict(four_cells_complete=True,same_candidate_pool=True,
            accounts_continuous=True,all_global_phases=True),implementation=implementation,protection=bundle.protection_record(),
        resources=dict(elapsed_seconds=time.monotonic()-started,peak_working_set_bytes=peak_memory(),
            input_file_bytes=sum(p.stat().st_size for p in bundle.reader.inputs),
            output_bytes=sum((bundle.settings.warehouse/r['path']).stat().st_size for r in outputs.values())),
        known_limits=source['known_limits']+['Price indices exclude costs and dividend reinvestment; not executable ETF alpha.',
            'Paired block intervals describe historical uncertainty, not independent quarterly or phase replications.'])
    report['publication_revision'] = revision_record
    json_new(directory/'comparison.json',json_values(report))
    return dict(comparison=file_reference(bundle.settings,directory/'comparison.json'),summary=json_values(summaries))


# Publication-only revision validation; no financial calculation changes are accepted here.
def validate_output_size_revision(original, current):
    import ast
    marker = '\n# Publication-only revision validation;'
    current = current.split(marker,1)[0]
    current = current.replace('peak_memory=lambda: None, publication_revision=None):','peak_memory=lambda: None):',1)
    current = current.replace('    revision_record = comparison_source_revision(bundle, source, implementation, publication_revision)',
        "    if implementation['files_sha256'] != source['implementation']['files_sha256']:\n"
        "        raise ValueError('比较代码与本轮执行版本不同，须明确修订而非静默重算')",1)
    current = current.replace("    report['publication_revision'] = revision_record\n",'',1)
    bad = "bundle.settings.warehouse[r['path']]"
    if original.count(bad) != 1:
        raise ValueError('原比较代码不是指定的体积统计错误版本')
    expected = original.replace(bad,"bundle.settings.warehouse/r['path']",1)
    if ast.dump(ast.parse(expected)) != ast.dump(ast.parse(current)):
        raise ValueError('发布修订包含其他计算改变，不能复用本次研究验收')


def comparison_source_revision(bundle, source, implementation, revision):
    before, after = source['implementation']['files_sha256'], implementation['files_sha256']
    if before == after:
        if revision is not None:
            raise ValueError('源码未变化，不接受多余发布修订')
        return None
    changed = sorted(name for name in set(before)|set(after) if before.get(name) != after.get(name))
    if revision != 'output_size_path_fix_v1' or changed != ['scheduled_compare.py']:
        raise ValueError('比较源码发生变化；只允许显式指定并验证的体积统计修订，训练/执行/评价实现必须相同')
    original = bundle.reader.file(source['outputs']['executed_source/scheduled_compare.py']).read_text(encoding='utf-8')
    validate_output_size_revision(original,Path(__file__).read_text(encoding='utf-8'))
    return dict(revision=revision,reason='Correct output byte path join after failed comparison publication',
        original_sha256=before['scheduled_compare.py'],revised_sha256=after['scheduled_compare.py'],
        calculations_unchanged_verified_by_ast=True,training_predictions_accounts_reused=True)
