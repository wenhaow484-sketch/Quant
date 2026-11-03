"""从明确验收版本增量构建月度机器学习候选样本。"""
from functools import lru_cache
import json

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .config import within_root
from .cross_month import build_cross_month
from .history_runner import history_catalog
from .lake import json_new, parquet_new, sha256
from .market_cache import combined_calendar
from .market_month import file_reference, read_json_reference
from .open_returns import FEATURES, build_open_labels, window_requirements
from .post_open_core import BRIDGE_POLICY, read_open_core
from .research_dataset import KEY
from .return_identity import load_identity_evidence

POLICY = 'shsz-ml-monthly-v1'
HORIZONS = (5, 10, 20)


def verified_inputs(settings, acceptance):
    report = read_json_reference(settings, acceptance)
    periods = list(pd.period_range('2021-01', '2026-10', freq='M').astype(str))
    pairs = list(zip(periods, periods[1:]))
    if (report.get('kind') != 'history_completion_batch_acceptance_v1' or report.get('pass') is not True
            or sorted(report['monthly']) != periods
            or set(report['completed_open_close_boundaries']) != {':'.join(p) for p in pairs}):
        raise ValueError('需要已验收的70个月及69个连续边界')
    plan = read_json_reference(settings, report['history_plan'])
    with duckdb.connect(str(history_catalog(settings, plan)), read_only=True) as con:
        selections = {p: json.loads(s) for p, s in con.execute('SELECT * FROM history_months').fetchall()}
        calendars = dict(con.execute('SELECT * FROM history_calendars').fetchall())
    for period, item in report['monthly'].items():
        if item['base_core'] != selections[period]['core_reference']:
            raise ValueError(f'{period} 台账版本与验收不一致')
    calendar = combined_calendar(settings, [json.loads(calendars[y]) for y in sorted(calendars)], periods)
    return report, periods, pairs, calendar


def audit_month(frame, calendar):
    dates = pd.DatetimeIndex(frame.trade_date)
    positions = calendar.get_indexer(dates)
    if (positions < 0).any() or frame.duplicated(KEY).any() or frame.research_ready.ne(False).any():
        raise ValueError('候选日期、业务键或研究标记异常')
    if 'security_id' in frame and (frame.security_id.isna().any() or frame.duplicated(['security_id', 'trade_date']).any()):
        raise ValueError('稳定证券身份缺失或重复')
    entry = frame.historical_entry_candidate.fillna(False) & frame.is_st.eq(False).fillna(False)
    entry &= frame.is_suspended.eq(False).fillna(False) & ~frame.identity_warning.fillna(True)
    if not np.array_equal(entry.to_numpy(dtype=bool), frame.entry_candidate.to_numpy(dtype=bool)):
        raise ValueError('入场资格必须只由T日证据决定')
    def market_date(offset):
        return pd.Series(calendar.take(np.minimum(positions + offset, len(calendar) - 1)), index=frame.index).where(positions + offset < len(calendar))
    def timestamp(day, hours, minutes):
        return (day + pd.Timedelta(hours=hours, minutes=minutes)).dt.tz_localize('Asia/Shanghai')
    def same(left, right):
        pd.testing.assert_series_equal(left, right, check_names=False, check_dtype=False)
    same(frame.feature_available_at, timestamp(frame.trade_date, 15, 1))
    same(frame.earliest_decision_at, timestamp(market_date(1), 9, 30))
    same(frame.label_open_post_entry_date, market_date(1))
    for h in HORIZONS:
        end = market_date(h + 1)
        same(frame[f'label_open_post_exit_date_{h}'], end)
        same(frame[f'label_open_post_available_at_{h}'], timestamp(end, 15, 1))
        same(frame[f'label_open_post_valid_{h}'], frame[f'label_open_post_{h}'].notna())
        if not np.isfinite(frame[f'label_open_post_{h}'].dropna().to_numpy(dtype=float)).all():
            raise ValueError('有效标签含非有限值')
    finite = np.isfinite(frame[list(FEATURES)].to_numpy(dtype=float)).all(axis=1)
    if (frame.features_valid & ~finite).any():
        raise ValueError('有效特征含非有限值')


def build_history_marts(settings, acceptance, *, only=None, progress=print):
    report, periods, pairs, calendar = verified_inputs(settings, acceptance)
    months = report['monthly']
    requested = set(periods if only is None else only)
    if not requested or not requested.issubset(periods):
        raise ValueError('选择月份超出已验收历史')
    root = within_root(settings.mart, f"candidate/{POLICY}/{acceptance['sha256']}")
    root.mkdir(parents=True, exist_ok=True)
    summaries = {}
    identity_refs = []
    for item in months.values():
        quality = read_json_reference(settings, item['base_core']['quality'])
        ref = quality.get('source', {}).get('identity_resolution')
        if ref and ref not in identity_refs:
            identity_refs.append(ref)

    @lru_cache(maxsize=1)
    def identity():
        return load_identity_evidence(settings, identity_refs)

    @lru_cache(maxsize=5)
    def load(period):
        item = months[period]
        ref = item['open_selection']
        if read_json_reference(settings, ref)['base_core'] != item['base_core']:
            raise ValueError(f'{period} open绑定了其他Core')
        data, opened, quality = read_open_core(settings, ref)
        universe = data['universe']
        if (len(universe) != item['security_days'] or not opened['coverage_complete']
                or set(universe.trade_date) != set(calendar[calendar.strftime('%Y-%m') == period])):
            raise ValueError(f'{period} Core实际键与验收或日历不符')
        for name, table in data.items():
            if table.duplicated(KEY).any() or len(table) != len(universe):
                raise ValueError(f'{period} {name} Core键不完整')
        listed, delisted = {}, {}
        for field in ('pool_review', 'lifecycle_addendum'):
            if quality.get(field):
                facts = read_json_reference(settings, quality[field]).get('facts_used', [])
                for fact in facts:
                    if fact['kind'] in ('listed', 'delisted'):
                        (listed if fact['kind'] == 'listed' else delisted)[fact['stock_code']] = fact['date']
        delisted.update({f['stock_code']: f['known_delisting_date'] for f in quality.get('known_later_delisted_coverage', [])})
        cols = {'universe': ['entry_candidate', 'identity_warning', 'security_id', 'identity_resolution_id'],
                'status_daily': ['is_st', 'is_suspended'], 'daily_prices': ['raw_batch_id'],
                'adjusted_close': ['raw_batch_id', 'close_post'], 'post_open': ['open_post', 'open_post_verified']}
        return {k: data[k][KEY + [c for c in v if c in data[k]]] for k, v in cols.items()}, listed, delisted

    @lru_cache(maxsize=5)
    def bridge(pair):
        item = report['completed_open_close_boundaries'][':'.join(pair)]
        expected = [months[p]['open_selection'] for p in pair]
        codes = set()
        for ref in item['open_evidence']:
            value = read_json_reference(settings, ref)
            if (value.get('kind') != BRIDGE_POLICY or value['pass'] is not True or value['periods'] != list(pair)
                    or value['core_references'] != expected or value['verified_keys'] != value['expected_keys']
                    or value['maximum_price_differences'] != {'open_post': 0., 'close_post': 0.}):
                raise ValueError(f'{pair} 独立open/close证据不符')
            raw = value['probe_reference']['record']
            meta = read_json_reference(settings, {'path': raw['manifest_path'], 'sha256': raw['manifest_sha256']})
            if meta['batch_id'] != raw['batch_id'] or sha256(within_root(settings.warehouse, meta['parquet_path'])) != meta['parquet_sha256']:
                raise ValueError(f'{pair} 独立Raw证据哈希不符')
            codes.update(value['symbols'])
        actual = set().union(*(set(load(p)[0]['universe'].stock_code) for p in pair))
        if codes != actual or item['verified_rows'] != sum(months[p]['security_days'] for p in pair):
            raise ValueError(f'{pair} 独立证据候选并集不完整')
        return {'periods': list(pair), 'symbols': codes}

    for period in periods:
        if period not in requested:
            continue
        manifest = root / f'{period}.json'
        if manifest.exists():
            summaries[period] = read_partition(settings, file_reference(settings, manifest))[0]
            if summaries[period]['acceptance'] != acceptance or summaries[period]['period'] != period:
                raise ValueError('已发布月版本不符')
            progress({'month': period, 'reused': True, 'rows': summaries[period]['rows']})
            continue
        window = window_requirements(calendar, period, horizons=HORIZONS)
        context = [p for p in window['required_months'] if p in months]
        days = calendar[calendar.strftime('%Y-%m').isin(window['required_months'])]
        components = {p: load(p) for p in context}
        tables = {k: pd.concat([v[0][k] for v in components.values()], ignore_index=True) for k in components[period][0]}
        listed, delisted = {}, {}
        for p, (_, listings, retirements) in components.items():
            if p <= period:
                listed.update(listings)
            delisted.update(retirements)
        coverage = [bridge(pair) for pair in pairs if set(pair).issubset(context)]
        features, fq = build_cross_month(tables, days, target_period=period,
            source_versions=[months[p]['base_core'] for p in context], listed=listed, identity_evidence=identity())
        versions = [{'period': p, 'selection': months[p]['open_selection']} for p in context]
        frame, labels = build_open_labels(features, tables, days, target_period=period, source_versions=versions,
            bridge_coverage=coverage, delisted=delisted, identity_evidence=identity(), horizons=HORIZONS)
        for h in HORIZONS:
            column = f'momentum_status_{h}'
            frame[column] = features[column]
        audit_month(frame, calendar)
        path = root / f'{period}.parquet'
        if path.exists():
            # 完整Parquet可能已落盘，但进程在发布清单前中断。
            with duckdb.connect() as con:
                old = con.execute('SELECT * FROM read_parquet(?)', [str(path)]).fetchdf()
            for name in frame.select_dtypes(include=['datetimetz']):
                old[name] = old[name].dt.tz_convert('Asia/Shanghai')
            pd.testing.assert_frame_equal(old, frame, check_dtype=False, check_exact=True)
        else:
            parquet_new(frame, path)
        summary = {'policy': POLICY, 'period': period, 'acceptance': acceptance, 'partition': file_reference(settings, path),
            'rows': len(frame), 'stocks': fq['historical_stock_count'], 'entry_rows': int(frame.entry_candidate.sum()),
            'feature_nonnull': {k: int(frame[k].notna().sum()) for k in FEATURES}, 'features_valid': int(frame.features_valid.sum()),
            'feature_reasons': {k: fq['window_status_counts'][k] for k in fq['window_status_counts'] if k.startswith('momentum_status_')},
            'entry_reasons': frame.entry_status.value_counts().astype(int).to_dict(),
            'labels': labels['horizon_statistics'], 'versions': versions, 'calendar_hash': fq['calendar_version'],
            'identity_evidence': identity()['references'] if identity() else [], 'research_ready': False}
        json_new(manifest, summary)
        summaries[period] = summary
        progress({'month': period, 'rows': len(frame), 'valid20': labels['horizon_statistics']['20']['valid']})
    return root, summaries


def read_partition(settings, reference):
    summary = read_json_reference(settings, reference)
    path = within_root(settings.warehouse, summary['partition']['path'])
    if (summary['policy'] != POLICY or summary['research_ready'] is not False
            or sha256(path) != summary['partition']['sha256']):
        raise ValueError('机器学习月分区哈希或策略不符')
    return summary, path
