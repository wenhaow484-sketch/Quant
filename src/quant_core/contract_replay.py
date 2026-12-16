"""冻结预测的A/B/C分项对照。先对账A，全部验收后才发布新清单。"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import types

import duckdb
import numpy as np
import pandas as pd

from .backtest_contract import BacktestContract, comparison_contracts
from .config import within_root
from .frozen_inputs import frozen_history_inputs
from .frozen_source import TOP4_COMMIT, implementation_record, verify_frozen_source, verify_git_source
from .identity_events import official_evidence
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader, load_execution_bars
from .top4_attribution import reconcile
from .top4_portfolio import portfolio_metrics, simulate
from .top4_ranking import rank_candidates, tie_statistics

KINDS = ('nav', 'orders', 'holdings')
STRATEGIES = ('xgb', 'reversal')
IMPLEMENTATION_FILES = ('backtest_contract.py','top4_portfolio.py','top4_ranking.py','contract_replay.py',
    'replay_inputs.py','frozen_inputs.py','frozen_source.py','top4_attribution.py','market_cache.py','open_returns.py')


def load_comparison_config(path):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if (set(value) != {'kind','strategies','phases','groups'} or value['kind'] != 'backtest_contract_abc_v1'
            or value['strategies'] != list(STRATEGIES) or set(value['groups']) != {'A','B','C'}):
        raise ValueError('不支持的分项对照设计')
    groups = {k: BacktestContract.from_record(v) for k,v in value['groups'].items()}
    expected = comparison_contracts()
    # 此入口只重放本次既定设计；通用simulate支持独立周期等其他显式契约。
    if groups != expected or value['phases'] != list(range(groups['A'].rebalance_interval)):
        raise ValueError('冻结A/B/C须保持原实验参数、单项差异和全部相位，不能搜索配置')
    return value, groups


@contextmanager
def legacy_engine(recorded):
    """只在内存装载已验源的原Git模块，不切换工作区或永久保留第二套引擎。"""
    verify_git_source(recorded, TOP4_COMMIT, {'top4_research.py','top4_portfolio.py'})
    repo = Path(__file__).resolve().parents[2]
    code = subprocess.run(['git','cat-file','blob',f'{TOP4_COMMIT}:src/quant_core/top4_portfolio.py'], env=dict(os.environ),
                          cwd=repo, check=True, capture_output=True).stdout
    if hashlib.sha256(code).hexdigest() != recorded['top4_portfolio.py']:
        raise ValueError('原引擎Git blob校验失败')
    name = '_quant_original_top4_execution'
    module = types.ModuleType(name)
    sys.modules[name] = module
    try:
        exec(compile(code, f'git:{TOP4_COMMIT}:top4_portfolio.py', 'exec'), module.__dict__)
        yield module
    finally:
        sys.modules.pop(name, None)


def assert_legacy_equal(actual, frozen, prior):
    corrected = 0
    for kind, frame, old in zip(KINDS, actual, frozen):
        keys = ['strategy','phase','date'] + (['side','security_id'] if kind == 'orders' else ['security_id'] if kind == 'holdings' else [])
        frame = frame.sort_values(keys).reset_index(drop=True)
        old = old.sort_values(keys).reset_index(drop=True)
        if kind == 'orders':
            mismatch = frame.signal_date.ne(old.signal_date)
            allowed = old.phase.eq(0)&old.side.eq('sell')&old.signal_date.eq(frozen[0].date.max())&frame.signal_date.eq(prior)
            if (mismatch&~allowed).any():
                raise ValueError('基线存在未解释的信号来源差异')
            corrected += int(mismatch.sum())
            frame = frame.drop(columns='signal_date')
            old = old.drop(columns='signal_date')
        pd.testing.assert_frame_equal(frame[old.columns], old, check_dtype=False, rtol=1e-12, atol=1e-8)
    return corrected


def board(code):
    return 'STAR' if code.startswith(('688','689')) else 'ChiNext' if code.startswith(('300','301')) else 'SH_main' if code.endswith('.SH') else 'SZ_main'


def form_selections(reader, review, groups, old_top, first_signal, last_signal, progress):
    selections, audits, boundary_members = [], [], []
    prediction_rows = 0
    with duckdb.connect(config={'threads':2,'memory_limit':'768MB','temp_directory':''}) as con:
        for name, ref in sorted(review['outputs'].items()):
            if not name.startswith('rank_') or not first_signal.strftime('%Y-%m') <= name[5:12] <= last_signal.strftime('%Y-%m'):
                continue
            path = reader.file(ref)
            frame = con.execute("SELECT * FROM read_parquet(?) WHERE stage='test' AND trade_date BETWEEN ? AND ?", [str(path),first_signal,last_signal]).df()
            prediction_rows += len(frame)
            for day, daily in frame.groupby('trade_date', sort=True):
                for strategy in STRATEGIES:
                    old = rank_candidates(daily, strategy, groups['A'])
                    # 独立对照原保存的全池排名，不只核对已选Top4。
                    np.testing.assert_array_equal(old['rank'], daily.loc[old.index, strategy+'_rank'])
                    new = rank_candidates(daily, strategy, groups['C'])
                    stats = tie_statistics(old, groups['A'].max_positions)
                    stats['strategy'] = strategy
                    stats['top4_contains_exact_tie'] = bool(old.head(4).score.duplicated().any())
                    stats['selection_changed'] = set(old.head(4).security_id) != set(new.head(4).security_id)
                    stats['ranked_identity_changed'] = old.head(4).security_id.tolist() != new.head(4).security_id.tolist()
                    stats['replaced_seats'] = len(set(new.head(4).security_id)-set(old.head(4).security_id))
                    audits.append(stats)
                    if stats['boundary_tie_crosses']:
                        tied = old.loc[old.score.eq(old.score.iloc[3])].copy()
                        tied['strategy'] = strategy
                        tied['board'] = tied.stock_code.map(board)
                        tied['selected_legacy'] = tied['rank'].le(4)
                        tied['selected_hash'] = tied.security_id.isin(new.head(4).security_id)
                        tied['uniform_expected_weight'] = stats['boundary_slots']/stats['boundary_tie_size']
                        tied['code_percentile_in_tie'] = np.arange(1,len(tied)+1)/len(tied)
                        boundary_members.append(tied)
                    for group, ranked in (('A',old),('B',old),('C',new)):
                        picks = ranked.head(groups[group].max_positions).copy()
                        picks['group'] = group
                        picks['strategy'] = strategy
                        picks['board'] = picks.stock_code.map(board)
                        selections.append(picks)
            progress(dict(prediction_partition=name, test_rows=len(frame)))
    selected = pd.concat(selections, ignore_index=True)
    keys = ['strategy','trade_date','rank','security_id','stock_code']
    expected = old_top.loc[old_top.strategy.isin(STRATEGIES),keys].sort_values(keys).reset_index(drop=True)
    actual = selected.loc[selected.group.eq('A'),keys].sort_values(keys).reset_index(drop=True)
    pd.testing.assert_frame_equal(actual,expected,check_dtype=False)
    boundary = pd.concat(boundary_members,ignore_index=True) if boundary_members else pd.DataFrame(columns=['trade_date','strategy','security_id','stock_code','board','selected_legacy','selected_hash','uniform_expected_weight','code_percentile_in_tie'])
    return selected, pd.DataFrame(audits), boundary, prediction_rows


def independent_accounts(nav, orders, holdings, bars, calendar, contract, *, execution_on=None):
    """直接价格比值、市场日索引及费用算式，独立于撮合函数核算全部成功交易。"""
    buys = {}
    max_error = 0.
    checked = 0
    for row in orders.itertuples(index=False):
        if row.status != 'simulated':
            if row.fee != 0 or row.slippage != 0 or pd.notna(row.gross):
                raise ValueError('失败订单产生现金流')
            continue
        key = (row.strategy,row.phase,row.security_id,row.due_date)
        bar = bars[row.date][row.security_id]
        if row.side == 'buy':
            expected = row.units*bar.open
            due = calendar.get_loc(row.date) + contract.hold_market_days
            matches=(row.due_date==calendar[due] if due<len(calendar) else
                     contract.incomplete_cycle_policy=='continuous' and pd.isna(row.due_date))
            if not matches:
                raise ValueError('实际计划持仓市场日与契约冲突')
            buys[key] = (row.gross,bar.open_post)
        else:
            principal, entry = buys[key]
            expected = principal*bar.open_post/entry
        rates = execution_on(row.date) if execution_on else contract.execution
        fee = max(rates.minimum,rates.commission*expected)
        if row.side == 'sell':
            fee += rates.stamp*expected
        errors = [abs(row.gross-expected),abs(row.fee-fee),abs(row.slippage-rates.slippage*expected)]
        max_error = max(max_error,*errors)
        checked += 1
    if max_error > 1e-7:
        raise ValueError('独立报价比值或费用算式不一致')
    return dict(successful_orders_checked=checked,maximum_price_and_cost_error=max_error)


def order_differences(left, right, label):
    keys = ['strategy','phase','date','side','security_id','due_date']
    fields = ['stock_code','status','units','gross','fee','slippage','cash_after','rank','buy_cap']
    merged = left[keys+fields].merge(right[keys+fields],on=keys,how='outer',suffixes=('_before','_after'),indicator=True,validate='one_to_one')
    changed = merged['_merge'].ne('both')
    for key in fields:
        a,b = merged[key+'_before'],merged[key+'_after']
        if key in ('stock_code','status'):
            same = a.eq(b)|(a.isna()&b.isna())
        else:
            same = pd.Series(np.isclose(a.to_numpy(dtype=float),b.to_numpy(dtype=float),rtol=1e-12,atol=1e-8,equal_nan=True),index=merged.index)
        merged[key+'_changed'] = ~same
        changed |= ~same
    return merged.loc[changed].assign(comparison=label).rename(columns={'_merge':'presence'})


def run_comparison(settings, review_ref, facts_ref, configuration, *, progress=print, peak_memory=lambda: None, verify_only=False):
    started = time.monotonic()
    implementation = implementation_record(IMPLEMENTATION_FILES)
    config_record, groups = load_comparison_config(configuration)
    config_sha = sha256(configuration)
    reader = FrozenReader(settings)
    review = reader.json(review_ref)
    baseline = reader.json(review['source'])
    if (review['acceptance'] != baseline['acceptance'] or review['partitions'] != baseline['partitions']
            or review['model_sha256'] != baseline['model_sha256']):
        raise ValueError('冻结模型、预测或Mart来源冲突')
    verify_frozen_source(baseline, mode='recalculate')
    provenance = verify_git_source(review['implementation_sha256'],TOP4_COMMIT,{'top4_research.py','top4_portfolio.py'})
    for key, actual in (('pandas',pd.__version__),('numpy',np.__version__),('duckdb',duckdb.__version__)):
        if review['versions'][key] != actual:
            raise ValueError(f'原执行环境不一致 {key}；须在记录环境中复现')
    a = groups['A']
    if (review['initial_cash'] != a.initial_cash or review['hold_market_days'] != a.hold_market_days
            or review['cycle_market_days'] != a.rebalance_interval or review['execution']['base'] != a.record()['execution']
            or review['fixed_buy_cap_prior_close_multiple'] != a.buy_cap_multiple):
        raise ValueError('显式legacy契约与原清单冲突')
    model_path = (Path(review['source']['path']).parent/'model.ubj').as_posix()
    reader.file(dict(path=model_path,sha256=baseline['model_sha256']))
    reader.json(review['acceptance'])
    history, _, _, calendar, snapshot = frozen_history_inputs(settings, review['acceptance'])
    history['_acceptance_ref'] = review['acceptance']
    for ref in snapshot['quality_references']:
        reader.json(ref)
    for ref in snapshot['calendar_references']:
        reader.calendar(ref)
    with duckdb.connect() as con:
        frozen = [con.execute("SELECT * FROM read_parquet(?) WHERE scenario='base' AND strategy IN ('xgb','reversal') ORDER BY strategy,phase,date",
                  [str(reader.file(review['outputs'][name+'.parquet']))]).df() for name in KINDS]
        old_top = con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(review['outputs']['test_top4.parquet']))]).df()
    days = pd.DatetimeIndex(sorted(frozen[0].date.unique()))
    if not days.equals(calendar[(calendar >= days[0])&(calendar <= days[-1])]):
        raise ValueError('实际旧账本区间不是同一冻结市场日历')
    prior = calendar[calendar < days[0]][-1]
    all_picks,ties,boundary,prediction_rows = form_selections(reader,review,groups,old_top,prior,days[-1],progress)
    selected = set(all_picks.security_id)
    bars,delisted,scope = load_execution_bars(reader,history,review['partitions'],calendar,selected,prior,days[-1],progress)
    facts = reader.json(facts_ref)
    if facts.get('kind') != 'verified-lifecycle-audit-v1':
        raise ValueError('需要已有官方生命周期证据')
    official = {}
    for fact in facts['facts']:
        if fact['kind'] == 'delisted':
            official_evidence(settings,fact['official'])
            reader.file(fact['official']['document'])
            official[fact['stock_code']] = pd.Timestamp(fact['date'])
    # 台账仅作前后保护检查，不参与数据版本选择或兼容门。
    ledger_paths = [settings.state/'api_control.duckdb']
    plan = reader.json(history['history_plan'])
    from .history_runner import history_catalog
    ledger_paths.append(history_catalog(settings,plan))
    ledger_before = {p:sha256(p) for p in ledger_paths if p.is_file()}
    frames = {key:[] for key in KINDS}
    diagnostic_rows, intent_rows, metrics, validations = [], [], [], {}
    corrected = 0
    with legacy_engine(review['implementation_sha256']) as original:
        for group, base_contract in groups.items():
            if verify_only and group != 'A':
                continue
            group_frames = {key:[] for key in KINDS}
            for strategy in STRATEGIES:
                picks = all_picks.loc[all_picks.group.eq(group)&all_picks.strategy.eq(strategy)].sort_values(['trade_date','rank'])
                signals = {}
                for day, part in picks.groupby('trade_date'):
                    signals[day] = []
                    for row in part.itertuples(index=False):
                        bar = bars.get(day,{}).get(row.security_id)
                        if bar is None or bar.stock_code != row.stock_code:
                            raise ValueError('新入选信号日缺行情或有效身份代码冲突')
                        signals[day].append((row.rank,row.security_id,row.stock_code,bar.close))
                for phase in config_record['phases']:
                    cfg = replace(base_contract,phase=phase)
                    diag, intents = [], []
                    actual = simulate(days,prior,bars,signals,strategy,phase,'base',delisted,contract=cfg,diagnostics=diag,intents=intents)
                    if group == 'A':
                        old = [f.loc[f.strategy.eq(strategy)&f.phase.eq(phase)] for f in frozen]
                        corrected += assert_legacy_equal(actual,old,prior)
                        old_calculation = original.simulate(days,prior,bars,signals,strategy,phase,'base',delisted)
                        assert_legacy_equal(old_calculation,old,prior)
                    for name, frame in zip(KINDS,actual):
                        group_frames[name].append(frame)
                    diagnostic_rows.extend(dict(group=group,**r) for r in diag)
                    intent_rows.extend(dict(group=group,**r) for r in intents)
                    nav,orders,holdings = actual
                    metric = portfolio_metrics(nav,orders,cfg.initial_cash)
                    attempts = metric.pop('attempts')
                    metric.update({f'{side}_{status}':sum(n for key,n in attempts.items() if key.startswith(side+':') and (key.endswith(':simulated') == (status=='filled')))
                                   for side in ('buy','sell') for status in ('filled','rejected')})
                    metric.update(mean_positions=float(nav.positions.mean()),empty_days=int(nav.positions.eq(0).sum()),
                                  strategy=strategy,phase=phase,group=group)
                    metrics.append(metric)
            complete = [pd.concat(group_frames[k],ignore_index=True) for k in KINDS]
            lots,daily,blocked,errors = reconcile(*complete,official,initial_cash=base_contract.initial_cash)
            independent = independent_accounts(*complete,bars,days,base_contract)
            validations[group] = dict(reconciliation=errors,independent=independent)
            for name, frame in zip(KINDS,complete):
                frames[name].append(frame.assign(group=group))
            frames.setdefault('trade_attribution',[]).append(lots.assign(group=group))
            frames.setdefault('daily_reconciliation',[]).append(daily.assign(group=group))
            progress(dict(group_completed=group,paths=len(STRATEGIES)*len(config_record['phases']),maximum_account_error=errors['lifetime']))
    frames = {name:pd.concat(items,ignore_index=True) for name,items in frames.items()}
    comparisons = [('A','B'),('B','C')] if not verify_only else []
    changes = [order_differences(frames['orders'].loc[frames['orders'].group.eq(left)],frames['orders'].loc[frames['orders'].group.eq(right)],left+'->'+right) for left,right in comparisons]
    if changes:
        frames['order_differences'] = pd.concat(changes,ignore_index=True)
    ties['executable_signal_day'] = ties.trade_date.isin([prior,*days[:-a.hold_market_days-1]])
    frames.update(selections=all_picks.loc[all_picks.group.eq('A')] if verify_only else all_picks,
                  tie_audit=ties,tie_boundary_members=boundary,
                  volume_diagnostics=pd.DataFrame(diagnostic_rows),order_intents=pd.DataFrame(intent_rows),phase_metrics=pd.DataFrame(metrics))
    first = []
    for left,right in comparisons:
        diffs = frames['order_differences'].loc[frames['order_differences'].comparison.eq(left+'->'+right)]
        for strategy in STRATEGIES:
            for phase in config_record['phases']:
                part = diffs.loc[diffs.strategy.eq(strategy)&diffs.phase.eq(phase)]
                navs = [frames['nav'].loc[frames['nav'].group.eq(g)&frames['nav'].strategy.eq(strategy)&frames['nav'].phase.eq(phase)] for g in (left,right)]
                nav_diff = ~np.isclose(navs[0].equity,navs[1].equity,atol=1e-8,rtol=1e-12)
                first.append(dict(comparison=left+'->'+right,strategy=strategy,phase=phase,
                    first_order_difference=part.date.min() if len(part) else pd.NaT,
                    first_nav_difference=navs[0].date.iloc[np.flatnonzero(nav_diff)[0]] if nav_diff.any() else pd.NaT,
                    changed_order_rows=len(part)))
    if first:
        frames['first_divergences'] = pd.DataFrame(first)
    reader.confirm_unchanged()
    if any(sha256(p) != digest for p,digest in ledger_before.items()) or sha256(configuration) != config_sha:
        raise ValueError('原台账或预注册配置发生变化')
    if implementation_record(IMPLEMENTATION_FILES)['files_sha256'] != implementation['files_sha256']:
        raise ValueError('执行期间源码发生变化，拒绝发布来源不确定的结果')
    directory = new_run_directory(settings)
    json_new(directory/'configuration.json',config_record)
    json_new(directory/'frozen_inputs.json',snapshot)
    outputs = {p.name:file_reference(settings,p) for p in directory.glob('*.json')}
    for name, frame in frames.items():
        if len(frame.columns):
            path = directory/(name+'.parquet')
            parquet_new(frame,path)
            outputs[name+'.parquet'] = file_reference(settings,path)
    report = dict(kind='backtest_contract_comparison_v1',status='complete',research_ready=False,
        operation='verify_legacy_execution' if verify_only else 'recalculate_frozen_predictions',
        run_id=directory.name,review=review_ref,facts=facts_ref,configuration=config_record,configuration_sha256=config_sha,
        frozen_model_sha256=baseline['model_sha256'],frozen_source_verification=provenance,
        input_snapshot=outputs['frozen_inputs.json'],actual_date_range=[str(days[0].date()),str(days[-1].date())],
        legacy_reported_date_range=review['portfolio_date_range'],sessions=len(days),prediction_rows=prediction_rows,
        unchanged_predictions=True,baseline_financial_match=True,legacy_git_engine_match=True,
        corrected_legacy_signal_rows=corrected,validation=validations,outputs=outputs,
        protected_inputs=list(reader.inputs.values()),protected_ledger_hashes=[dict(path=p.relative_to(settings.warehouse).as_posix(),sha256=d) for p,d in ledger_before.items()],
        original_hashes_preserved=True,pandadata_requests=0,read_scope=scope,
        input_file_bytes=sum(p.stat().st_size for p in reader.inputs),selected_execution_rows=reader.read_rows,
        output_parquet_bytes=sum((directory/name).stat().st_size for name in outputs if name.endswith('.parquet')),
        implementation=implementation,
        versions=dict(pandas=pd.__version__,numpy=np.__version__,duckdb=duckdb.__version__,python=sys.version),
        elapsed_seconds=time.monotonic()-started,peak_working_set_bytes=peak_memory(),
        execution_qualification='基于日线开盘报价与既定成交假设的模拟，开盘容量和排队成交尚未验证。',
        state_timing_verified=False,financial_research_pit_verified=False)
    # 清单是唯一发布点；任何计算、对账或写入失败都不会出现complete清单。
    json_new(directory/'comparison.json',report)
    return directory/'comparison.json'


def new_run_directory(settings):
    root = settings.warehouse/'models'/'backtest_contract_v1'
    root.mkdir(parents=True,exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='run-',dir=root))
