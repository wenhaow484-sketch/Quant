"""以冻结历史选择为输入，扫描逐日身份、价态指纹、生命周期及研究窗口。"""
from collections import defaultdict
from pathlib import Path
import tempfile
import time

import duckdb
import pandas as pd

from .config import within_root
from .identity_alias import OLD, ALIAS, EFFECTIVE, SECURITY_ID, read_resolution
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference, read_json_reference
from .market_month import read_lifecycle_facts
from .ml_mart import POLICY as MART_POLICY, read_partition, verified_inputs


def scan_history(settings, acceptance, *, progress=lambda _: None):
    started = time.monotonic()
    report, periods, _, calendar = verified_inputs(settings, acceptance)
    root = within_root(settings.warehouse, 'reports/identity_audit_v1')
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=root))
    mart_root = within_root(settings.mart, f"candidate/{MART_POLICY}/{acceptance['sha256']}")
    files, coverage, versions, matches, warnings, breaks, lifecycle, known_rows = [], [], [], [], [], [], [], []
    inputs = {}
    proofs = {}
    with duckdb.connect(config={'threads': 4, 'memory_limit': '1GB'}) as con:
        con.register('calendar', pd.DataFrame({'trade_date': calendar, 'seq': range(len(calendar))}))
        for period in periods:
            item = report['monthly'][period]
            base = item['base_core']
            selection = read_json_reference(settings, item['open_selection'])
            if selection['base_core'] != base or selection['period'] != period:
                raise ValueError('open版本与基础Core不符')
            quality = read_json_reference(settings, base['quality'])
            open_quality = read_json_reference(settings, selection['quality'])
            if (quality['structural_pass'] is not True or quality['execution_complete'] is not True
                    or open_quality['financial_pass'] is not True or not open_quality['coverage_complete']):
                raise ValueError('所选Core质量门未通过')
            proof = quality.get('source', {}).get('identity_resolution')
            if proof:
                evidence = read_resolution(settings, proof)
                proofs[period] = {'reference': proof, 'removed': evidence['absorbed_alias_security_days'],
                                  'checks': evidence.get('transition_checks'), 'official': evidence['official_evidence']}
            for field in ('pool_review', 'lifecycle_addendum'):
                if quality.get(field):
                    for fact in read_lifecycle_facts(settings, quality[field]):
                        if fact['kind'] in ('listed', 'delisted'):
                            lifecycle.append({k: fact[k] for k in ('stock_code', 'kind', 'date', 'source_url', 'evidence_id')})
            for ref in (base, selection):
                manifest = read_json_reference(settings, ref['manifest'])
                for part in manifest['files']:
                    path = within_root(within_root(settings.warehouse, ref['root']), part['path'])
                    if sha256(path) != part['sha256']:
                        raise ValueError('Core Parquet哈希不符')
                    inputs[path] = part['sha256']
                    if part['table'] in ('universe', 'daily_prices', 'adjusted_close', 'status_daily', 'post_open'):
                        con.read_parquet(str(path)).create_view(part['table'], replace=True)
            mart_ref = file_reference(settings, mart_root / f'{period}.json')
            mart, path = read_partition(settings, mart_ref)
            if mart['acceptance'] != acceptance or mart['period'] != period:
                raise ValueError('Mart与历史验收版本不符')
            inputs[path] = mart['partition']['sha256']
            con.read_parquet(str(path)).create_view('mart', replace=True)
            expected = item['security_days']
            for table in ('universe', 'daily_prices', 'adjusted_close', 'status_daily', 'post_open', 'mart'):
                [(n, distinct_keys, mismatch)] = con.execute(f'''
                    SELECT count(*), count(DISTINCT (stock_code,trade_date)),
                    count(*) FILTER (WHERE NOT research_ready IS FALSE OR strftime(trade_date,'%Y-%m')<>?)
                    FROM {table}''', [period]).fetchall()
                if n != expected or distinct_keys != expected or mismatch:
                    raise ValueError(f'{period} {table} 行数、唯一键、候选标记或月份异常')
                if table != 'universe' and con.sql(f'''
                    SELECT 1 FROM universe ANTI JOIN {table} USING(stock_code, trade_date) LIMIT 1''').fetchall():
                    raise ValueError(f'{period} {table} 候选键不齐')
            if con.sql('SELECT 1 FROM universe ANTI JOIN calendar USING(trade_date) LIMIT 1').fetchall():
                raise ValueError(f'{period} 非市场交易日')
            con.sql('''SELECT u.stock_code,u.trade_date,m.security_id,u.identity_warning,
                    coalesce(u.entry_candidate,false) AS core_entry, m.entry_candidate AS mart_entry,
                    m.features_valid,m.label_open_post_valid_20
                FROM universe u JOIN mart m USING(stock_code,trade_date)''').create_view('identity_days', replace=True)
            coverage.append(con.sql('''SELECT count(*) security_days,count(DISTINCT stock_code) codes,
                    count(DISTINCT security_id) identities,
                    count(*)-count(DISTINCT (security_id,trade_date)) duplicate_identity_surplus,
                    count(*) FILTER (WHERE security_id IS NULL) unknown_id,
                    count(*) FILTER (WHERE identity_warning IS TRUE) warnings,
                    count(*) FILTER (WHERE identity_warning IS NULL) unknown_warning
                FROM identity_days''').df().assign(period=period))
            files.append(con.sql('''SELECT stock_code,security_id,min(trade_date) first_seen,max(trade_date) last_seen,
                    count(*) security_days,count(*) FILTER (WHERE identity_warning IS TRUE) warnings
                FROM identity_days GROUP BY ALL ORDER BY stock_code,security_id''').df().assign(period=period))
            warnings.append(con.sql('''SELECT * FROM identity_days WHERE identity_warning IS DISTINCT FROM false
                OR security_id IS NULL ORDER BY stock_code,trade_date''').df())
            # 只对有真实成交的记录比指纹，跳过共同停牌的零价/零量记录。
            matches.append(con.sql('''
                SELECT trade_date, list(stock_code ORDER BY stock_code) codes, count(*) codes_count
                FROM daily_prices WHERE volume_native>0 AND amount_native>0 AND open>0 AND low>0
                GROUP BY trade_date,open,high,low,close,volume_native,amount_native
                HAVING count(*)>1 ORDER BY trade_date,codes''').df())
            breaks.append(con.sql('''SELECT stock_code,trade_date,seq
                FROM universe JOIN calendar USING(trade_date)
                QUALIFY seq-lag(seq) OVER(PARTITION BY stock_code ORDER BY seq)>1
                ORDER BY stock_code,trade_date''').df())
            known_rows.append(con.execute('''SELECT m.stock_code,m.trade_date,m.security_id,m.entry_candidate,
                    m.mom_5,m.mom_10,m.mom_20,m.label_open_post_5,m.label_open_post_10,m.label_open_post_20,
                    p.open,p.high,p.low,p.close,p.pre_close,p.volume_native,p.amount_native,p.trade_status_native,
                    a.close_post,o.open_post,o.open_post_verified,s.is_st,s.is_suspended
                FROM mart m JOIN daily_prices p USING(stock_code,trade_date)
                JOIN adjusted_close a USING(stock_code,trade_date) JOIN post_open o USING(stock_code,trade_date)
                JOIN status_daily s USING(stock_code,trade_date)
                WHERE m.stock_code IN (?,?) ORDER BY m.trade_date,m.stock_code''', [OLD, ALIAS]).df())
            versions.append(dict(period=period, base=base, open=item['open_selection'], mart=mart_ref))
            progress({'month': period, 'security_days': expected})
    history = pd.concat(files, ignore_index=True)
    monthly = pd.concat(coverage, ignore_index=True)
    warnings = pd.concat(warnings, ignore_index=True)
    known = pd.concat(known_rows, ignore_index=True)
    inside_breaks = pd.concat(breaks, ignore_index=True)
    # 月内按市场时钟检测，月间以同一完整日历计算间隔。
    dates = dict(zip(calendar, range(len(calendar))))
    history['first_index'] = history.first_seen.map(dates)
    history['last_index'] = history.last_seen.map(dates)
    history['missing_before_month'] = history.first_index - history.groupby('stock_code').last_index.shift() - 1
    external = pd.DataFrame(lifecycle).drop_duplicates()
    compare = history.merge(external, on='stock_code')
    date = pd.to_datetime(compare.date)
    contradiction = compare.loc[(compare.kind.eq('listed') & compare.first_seen.lt(date)) |
                                 (compare.kind.eq('delisted') & compare.last_seen.ge(date))]
    transition = verify_legacy_windows(known, calendar)
    artifacts = {'code_month': history, 'monthly': monthly, 'identity_warnings': warnings,
                 'price_fingerprint_matches': pd.concat(matches, ignore_index=True),
                 'within_month_gaps': inside_breaks, 'lifecycle_facts': external,
                 'lifecycle_month_conflicts': contradiction, 'legacy_identity': known}
    refs = {}
    for name, data in artifacts.items():
        path = directory / (name + '.parquet')
        parquet_new(data, path)
        refs[name] = file_reference(settings, path)
    summary = dict(policy='shsz-identity-audit-v1', acceptance=acceptance, research_ready=False,
        versions=versions, artifacts=refs, legacy_resolutions=proofs, legacy_window_checks=transition,
        months=len(periods), rows=int(monthly.security_days.sum()), codes=int(history.stock_code.nunique()),
        identities=int(history.security_id.nunique()), warnings=len(warnings),
        duplicate_identity_surplus=int(monthly.duplicate_identity_surplus.sum()),
        known_removed_alias_days=sum(v['removed'] for v in proofs.values()),
        price_fingerprint_match_days=len(artifacts['price_fingerprint_matches']),
        within_month_gap_count=len(inside_breaks), cross_month_gap_count=int(history.missing_before_month.gt(0).sum()),
        lifecycle_facts=len(external), lifecycle_conflict_months=len(contradiction),
        input_parquet_files=len(inputs), input_parquet_bytes=sum(p.stat().st_size for p in inputs),
        elapsed_seconds=time.monotonic()-started)
    path = directory / 'audit.json'
    json_new(path, summary)
    return path


def verify_legacy_windows(frame, calendar):
    if (frame.duplicated('trade_date').any() or not frame.security_id.eq(SECURITY_ID).all()
            or not frame.loc[frame.trade_date.lt(EFFECTIVE), 'stock_code'].eq(OLD).all()
            or not frame.loc[frame.trade_date.ge(EFFECTIVE), 'stock_code'].eq(ALIAS).all()):
        raise ValueError('已核验变码身份未在所选Mart复现')
    prices = frame.set_index('trade_date')
    switch = calendar.get_loc(EFFECTIVE)
    counts = defaultdict(int)
    for i in range(switch - 21, switch + 20):
        row = prices.loc[calendar[i]]
        for h in (5, 10, 20):
            for name, start, end, price in (
                (f'mom_{h}', i-h, i, 'close_post'), (f'label_open_post_{h}', i+1, i+h+1, 'open_post')
            ):
                if start < switch <= end:
                    counts[name + '_crossing'] += 1
                    if pd.isna(row[name]):
                        counts[name + '_null'] += 1
                        continue
                    expected = prices.at[calendar[end], price] / prices.at[calendar[start], price] - 1
                    if abs(row[name] - expected) > 1e-12:
                        raise ValueError(f'跨变码收益复算不符 {name}')
                    counts[name + '_match'] += 1
    return dict(counts)
