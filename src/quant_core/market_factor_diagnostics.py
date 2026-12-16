"""单因子历史报价诊断。候选和分组在信号日确定，报价在计划退出日成熟。"""
import json
from pathlib import Path
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .early_warmup import TARGETS as WARMUP_TARGETS
from .experiment_samples import KEYS
from .factor_diagnostics import evaluate_factor_day
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader
from .workbench_factors import active_factors


BUILTINS = {f.key:f.name for f in active_factors() if f.source != 'finance'}
NAMESPACE = 'market_factor_diagnostics_v1'


def _implementation():
    return {name:sha256(Path(__file__).with_name(name))
            for name in ('market_factor_diagnostics.py', 'factor_diagnostics.py')}


LOADED_IMPLEMENTATION = _implementation()


def label_sources(reader, periods, sources):
    """只选择已验收的标签发布。月份关联必须与因子的当月 Core 相符。"""
    late_pins = json.loads((PROJECT_ROOT/'config/research_reference_v1.json').read_bytes())['inputs']
    result = {}
    if any(p >= '2021-01' for p in periods):
        baseline = reader.json(late_pins['baseline'])
        if baseline['acceptance'] != sources['frozen']:
            raise ValueError('标签与冻结验收来源不一致')
        for ref in baseline['partitions']:
            p = Path(ref['path']).stem
            if p not in periods or p < '2021-01':
                continue
            part = reader.json(ref)
            if part['period'] != p or part['acceptance'] != late_pins['acceptance']:
                raise ValueError('标签月分区版本不一致')
            result[p] = _label_pin(reader, p, part['versions'], ref, part['partition'])
    if any(p < '2021-01' for p in periods):
        chosen, warmup_windows = {}, {}
        for p, window_ref in sources['windows'].items():
            if p in periods:
                window = reader.json(window_ref)
                if window['period'] != p or window['plan'] != sources['early_plan']:
                    raise ValueError('早期样本与行情版本的计划不符')
                chosen[p] = window['labels']
                if sources.get('warmup') and window.get('warmup')==sources['warmup']:
                    warmup_windows[p] = window['labels']
        if sources['labels']:
            accepted = reader.json(sources['labels'])
            if accepted['plan'] != reader.json(sources['early_plan'])['fingerprint']:
                raise ValueError('早期标签与行情版本的计划不符')
            chosen.update({p:m['open_mart'] for p,m in accepted['months'].items() if m['state'] == 'COMPLETED'})
        if sources.get('warmup'):
            for p in WARMUP_TARGETS:
                chosen.pop(p,None)
            chosen.update(warmup_windows)
        for p in sorted(set(periods) & chosen.keys()):
            if p >= '2021-01':
                continue
            ref = chosen[p]
            selection = reader.json(ref)
            quality = reader.json(selection['quality'])
            manifest = reader.json(selection['manifest'])
            if (not quality['structural_pass'] or quality['target_period'] != p
                    or manifest['inputs'] != quality['source_versions'] + [selection['quality']]):
                raise ValueError('早期标签未通过来源与月份核验')
            files = manifest['files']
            if len(files) != 1 or files[0]['table'] != 'dataset' or files[0]['rows'] != quality['rows']:
                raise ValueError('早期标签分区清单不完整')
            data = dict(path=selection['root']+'/'+files[0]['path'], sha256=files[0]['sha256'])
            result[p] = _label_pin(reader, p, quality['source_versions'], ref, data)
    return result


def _label_pin(reader, period, versions, ref, data):
    selections = [v['selection'] for v in versions if v['period'] == period]
    if len(selections) != 1:
        raise ValueError('标签未绑定唯一的当月开盘 Core')
    return dict(release=ref, data=data, open_selection=selections[0], base_core=reader.json(selections[0])['base_core'])


def _read(reader, ref, columns):
    with duckdb.connect() as con:
        return con.read_parquet(str(reader.file(ref))).select(*columns).df()


def load_values(reader, month, factor, custom=None):
    cols = KEYS + ['entry_candidate', 'feature_available_at', 'earliest_decision_at']
    original = _read(reader, month['data'], cols + ([] if custom else [factor]))
    if custom:
        values = _read(reader, custom['data'], KEYS + ['entry_candidate','value'])
        original = original.merge(values, on=KEYS+['entry_candidate'], how='left', validate='one_to_one', indicator=True)
        if len(original) != len(values) or not original.pop('_merge').eq('both').all():
            raise ValueError('公式与行情分区的证券日不匹配')
    else:
        original.rename(columns={factor:'value'}, inplace=True)
    original['trade_date'] = pd.to_datetime(original.trade_date).dt.normalize()
    if original.duplicated(KEYS).any():
        raise ValueError('行情分区的证券日重复')
    available = pd.to_datetime(original.feature_available_at, utc=True)
    decision = pd.to_datetime(original.earliest_decision_at, utc=True)
    signal_day = available.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize()
    if not signal_day.eq(original.trade_date).all() or (decision.notna() & ~available.lt(decision)).any():
        raise ValueError('行情信号时点与发布日历不一致')
    # 月末尚无下一交易日时仍能查看当日收盘截面，未来报价只从另外验收的标签取得。
    original['eligible'] = original.entry_candidate.fillna(False)
    return original


def attach_labels(frame, reader, pin, horizon):
    fields = {'label_open_post_entry_date':'entry', f'label_open_post_exit_date_{horizon}':'exit',
              f'label_open_post_available_at_{horizon}':'maturity', f'label_open_post_{horizon}':'target',
              f'label_open_post_valid_{horizon}':'valid'}
    if pin is None:
        return frame.assign(entry=pd.NaT, exit=pd.NaT, maturity=pd.NaT, target=np.nan, valid=False)
    label = _read(reader, pin['data'], KEYS + list(fields)).rename(columns=fields)
    label['trade_date'] = pd.to_datetime(label.trade_date).dt.normalize()
    out = frame.merge(label, on=KEYS, how='left', validate='one_to_one', indicator=True)
    if len(out) != len(label) or not out.pop('_merge').eq('both').all():
        raise ValueError('标签与行情分区的稳定身份、证券代码或日期不匹配')
    return out


def measure_month(frame, start, end, cutoff, groups, *, has_labels):
    daily, strata = [], []
    frame = frame.loc[frame.trade_date.between(start, end)].copy()
    maturity = pd.to_datetime(frame.maturity, utc=True)
    frame['mature'] = maturity.le(cutoff)
    frame['immature'] = maturity.gt(cutoff)
    frame['observed'] = frame.mature & frame.valid.fillna(False) & np.isfinite(frame.target)
    for day, universe in frame.groupby('trade_date', sort=True):
        pool = universe.loc[universe.eligible]
        stat, tiers = evaluate_factor_day(pool, 'value', groups, trade_date=day, label_column='target')
        pairs = pool.loc[pool.observed & np.isfinite(pool.value), ['value','target']]
        stat['ic'] = (pairs.value.corr(pairs.target)
                      if len(pairs) >= 20 and pairs.nunique().gt(1).all() else np.nan)
        stat.update(universe=len(universe), immature=int(pool.immature.sum()),
                    invalid_mature=int((pool.mature & ~pool.observed).sum()),
                    no_clock=int((~pool.mature & ~pool.immature).sum()), label_release=has_labels)
        dates = universe[['entry','exit']].drop_duplicates()
        if len(dates) != 1:
            raise ValueError('同一信号日的计划入场和收益实现日不唯一')
        for tier in tiers:
            tier.update(entry_date=dates.iloc[0]['entry'], realization_date=dates.iloc[0]['exit'])
        daily.append(stat)
        strata.extend(tiers)
    return daily, strata


def quote_chains(strata):
    """到期日和下一笔入场日相接才复利。时间缺口开启新的独立路径。"""
    strata = strata.sort_values(['quantile','trade_date']).copy()
    curves, origins = [], []
    for _, part in strata.groupby('quantile', sort=False):
        exits = {}
        for row in part.itertuples():
            origin, prior = exits.get(row.entry_date, (row.trade_date, 1.0))
            complete = row.selected > 0 and row.observed == row.selected and pd.notna(row.realization_date)
            value = prior * (1 + row.quote_return) if complete else np.nan
            if pd.notna(value):
                exits[row.realization_date] = (origin, value)
            curves.append(value)
            origins.append(origin)
    return strata.assign(path_start=origins, quote_nav=curves)


def run_diagnostic(settings, market_ref, factor, start, end, as_of, horizon=20, groups=5, progress=lambda _: None):
    from .market_formula_store import formula_catalog, _context

    reader = PublicationReader(settings)
    market = reader.json(market_ref)
    if market['kind'] != 'market_factor_history_v1' or LOADED_IMPLEMENTATION != _implementation():
        raise ValueError('行情版本或诊断实现不一致，请重新加载工作台')
    start, end, as_of = (pd.Timestamp(v).normalize() for v in (start, end, as_of))
    now = pd.Timestamp.now(tz='Asia/Shanghai')
    if (not start <= end <= as_of <= now.tz_localize(None).normalize()
            or horizon not in (5,10,20) or groups not in (5,10)):
        raise ValueError('信号区间、标签截止日、期限或组数无效')
    cutoff = min(now, (as_of + pd.Timedelta(days=1)).tz_localize(now.tz) - pd.Timedelta(microseconds=1))
    periods = pd.period_range(start, end, freq='M').astype(str).tolist()
    if not set(periods) <= set(market['periods']):
        raise ValueError('信号区间超出所选行情版本')
    custom = None if factor in BUILTINS else formula_catalog(settings, market_ref)[factor]
    labels = label_sources(reader, periods, market['sources'])
    pins, daily, strata = {}, [], []
    for period in periods:
        progress(period)
        month = market['months'].get(period)
        formula_month = custom['months'].get(period) if custom else None
        if not month or (custom and not formula_month):
            pins[period] = dict(status='pending_market' if not month else 'pending_formula')
            continue
        label = labels.get(period)
        if label and any(label[k] != month['source'][k] for k in ('base_core','open_selection')):
            raise ValueError('行情因子与标签来自不同的 Core 月版本 '+period)
        partition = None
        if custom:
            partition = reader.json(formula_month)
            definition = reader.json(custom['definition'])
            expected, _ = _context(market, period, definition['lookback'])
            if (partition['definition'] != custom['definition'] or partition['period'] != period
                    or partition['inputs'] != expected):
                raise ValueError('公式月分区的表达式、日期或回看行情与所选版本不一致')
        values = load_values(reader, month, factor, partition)
        values = attach_labels(values, reader, label, horizon)
        stats, tiers = measure_month(values, start, end, cutoff, groups, has_labels=label is not None)
        daily.extend(stats)
        strata.extend(tiers)
        pins[period] = dict(status='evaluated' if label else 'pending_labels', market=month['data'],
                            formula=formula_month, labels=label)
    if not daily:
        raise ValueError('所选日期没有已发布的因子交易日')
    folder = settings.reports/NAMESPACE/uuid4().hex
    folder.mkdir(parents=True)
    outputs = {}
    for name, rows in [('daily', pd.DataFrame(daily)), ('groups', quote_chains(pd.DataFrame(strata)))]:
        path = folder/(name+'.parquet')
        parquet_new(rows, path)
        outputs[name] = file_reference(settings, path)
    report = dict(kind=NAMESPACE, market=market_ref, factor=factor, name=custom['name'] if custom else BUILTINS[factor],
                  formula=custom['definition'] if custom else None, start=start.date().isoformat(),
                  end=end.date().isoformat(), cutoff=cutoff.isoformat(), horizon=horizon, groups=groups,
                  periods=pins, outputs=outputs, created=now.isoformat(), code=LOADED_IMPLEMENTATION)
    staging = folder/'report.json'
    json_new(staging, report)
    path = folder/('report-'+sha256(staging)+'.json')
    staging.rename(path)
    return file_reference(settings, path)


def saved_diagnostics(settings):
    reader = PublicationReader(settings)
    records = []
    for path in (settings.reports/NAMESPACE).glob('*/report-*.json'):
        ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=path.stem.removeprefix('report-'))
        records.append((ref, reader.json(ref)))
    return sorted(records, key=lambda item:item[1]['created'], reverse=True)
