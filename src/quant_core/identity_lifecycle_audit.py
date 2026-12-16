"""为有官方摘牌证据的既有NULL标签生成独立状态修订，不修改旧分区。"""
from pathlib import Path
import tempfile

import duckdb
import pandas as pd

from .config import within_root
from .identity_events import CODE, official_evidence
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference, read_json_reference
from .ml_mart import HORIZONS, POLICY, read_partition, verified_inputs


def lifecycle_revision(settings, acceptance, evidence_ref):
    source, periods, _, calendar = verified_inputs(settings, acceptance)
    evidence = read_json_reference(settings, evidence_ref)
    if evidence['kind'] != 'verified-lifecycle-audit-v1':
        raise ValueError('不支持的生命周期证据')
    records = {}
    for fact in evidence['facts']:
        code, kind, date = fact['stock_code'], fact['kind'], pd.Timestamp(fact['date'])
        if (kind not in ('listed', 'delisted') or not CODE.fullmatch(code)
                or pd.isna(date) or date.date().isoformat() != fact['date']
                or (code, kind) in records):
            raise ValueError('生命周期证据代码、日期或重复键非法')
        official_evidence(settings, fact['official'])
        records[code, kind] = date
    root = within_root(settings.mart, f"candidate/{POLICY}/{acceptance['sha256']}")
    paths, parts, membership = {}, [], []
    with duckdb.connect() as con:
        for period in periods:
            month_ref = file_reference(settings, root / f'{period}.json')
            manifest, parquet = read_partition(settings, month_ref)
            if manifest['acceptance'] != acceptance or manifest['period'] != period:
                raise ValueError('Mart选择不一致')
            paths[period] = month_ref
            month = con.execute('SELECT * FROM read_parquet(?) WHERE stock_code IN (SELECT unnest(?)) ORDER BY stock_code,trade_date',
                [str(parquet), sorted({code for code, _ in records})]).df()
            for (code, kind), date in records.items():
                same = month.loc[month.stock_code.eq(code)]
                invalid = same.loc[same.trade_date.lt(date) if kind == 'listed' else same.trade_date.ge(date)]
                if len(invalid):
                    membership.append({'period': period, 'stock_code': code, 'kind': kind,
                                       'rows': len(invalid), 'fact_date': str(date.date())})
                if kind == 'delisted':
                    changes = delisting_status_changes(same, date, calendar)
                    if len(changes):
                        parts.append(changes.assign(period=period, mart_sha256=month_ref['sha256']))
    output = (pd.concat(parts, ignore_index=True) if parts else
        pd.DataFrame(columns=['stock_code', 'trade_date', 'horizon', 'old_status', 'revised_status',
                              'delisted_date', 'entry_candidate', 'features_valid', 'period', 'mart_sha256']))
    root = within_root(settings.warehouse, 'reports/identity_lifecycle_revision_v1')
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=root))
    path = directory / 'label_status_patch.parquet'
    parquet_new(output, path)
    if len(output) and output.duplicated(['stock_code', 'trade_date', 'horizon']).any():
        raise ValueError('生命周期补丁业务键重复')
    changes = [{'stock_code': code, 'horizon': int(h), 'old_status': status, 'rows': int(n)}
        for (code, h, status), n in output.groupby(['stock_code','horizon','old_status']).size().items()]
    report = {'kind': 'identity_lifecycle_revision_v1', 'research_ready': False, 'acceptance': acceptance,
        'evidence': evidence_ref, 'artifact': file_reference(settings, path), 'changes': changes,
        'membership_conflicts': membership, 'candidate_rows': source['total_security_days'],
        'status_cells_revised': len(output), 'affected_security_days': len(output[['stock_code','trade_date']].drop_duplicates()),
        'mart_references': {period: paths[period] for period in sorted(set(output.period))}}
    path = directory / 'revision.json'
    json_new(path, report)
    return path


def delisting_status_changes(frame, date, calendar):
    """按既有标签优先级，修正跨官方摘牌日的NULL主因，保留旧原因。"""
    parts = []
    for h in HORIZONS:
        prefix = 'label_open_post_'
        status = prefix + f'status_{h}'
        end = frame[prefix + f'exit_date_{h}']
        relevant = frame.trade_date.lt(date) & end.ge(date)
        if (relevant & (frame[prefix + f'valid_{h}'] | frame[prefix + str(h)].notna())).any():
            raise ValueError('已证实摘牌后仍存在有效收益，须单独追查价格来源')
        candidates = frame.loc[relevant & frame[status].ne('delisted_by_planned_exit')]
        if len(candidates):
            start_position = calendar.get_indexer(candidates.trade_date)
            end_position = calendar.get_indexer(end.loc[candidates.index])
            if not ((start_position >= 0) & (end_position - start_position == h + 1)).all():
                raise ValueError('摘牌修订标签端点错位')
            parts.append(candidates[['stock_code','trade_date','entry_candidate','features_valid',status]]
                .rename(columns={status:'old_status'}).assign(horizon=h, revised_status='delisted_by_planned_exit',
                                                             delisted_date=date))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def read_revised_month(settings, revision_ref, period):
    """显式重放状态补丁，返回内存中的候选Mart。"""
    revision = read_json_reference(settings, revision_ref)
    if revision['kind'] != 'identity_lifecycle_revision_v1' or revision['research_ready'] is not False:
        raise ValueError('非候选生命周期修订')
    month_ref = revision['mart_references'][period]
    original, path = read_partition(settings, month_ref)
    if original['period'] != period or original['acceptance'] != revision['acceptance']:
        raise ValueError('状态补丁基础Mart选择不符')
    artifact = revision['artifact']
    patch = within_root(settings.warehouse, artifact['path'])
    if sha256(patch) != artifact['sha256']:
        raise ValueError('状态补丁哈希不符')
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame = con.execute('SELECT * FROM read_parquet(?)', [str(path)]).df()
        changes = con.execute('SELECT * FROM read_parquet(?) WHERE period=?', [str(patch), period]).df()
    return apply_status_patch(frame, changes, month_ref['sha256'])


def apply_status_patch(frame, changes, digest):
    key = ['stock_code', 'trade_date']
    if (changes.duplicated(key+['horizon']).any() or not changes.mart_sha256.eq(digest).all()
            or not changes.revised_status.eq('delisted_by_planned_exit').all()
            or not changes.horizon.isin(HORIZONS).all()):
        raise ValueError('状态补丁键、值或来源版本不符')
    result = frame.set_index(key)
    if not result.index.is_unique:
        raise ValueError('原Mart业务键重复')
    for horizon, part in changes.groupby('horizon'):
        keys = pd.MultiIndex.from_frame(part[key])
        status = f'label_open_post_status_{horizon}'
        rows = result.loc[keys]
        if (rows[f'label_open_post_{horizon}'].notna().any() or rows[f'label_open_post_valid_{horizon}'].any()
                or rows[status].tolist() != part.old_status.tolist()):
            raise ValueError('状态补丁与原始NULL标签或状态不符')
        result.loc[keys, status] = part.revised_status.to_numpy()
    return result.reset_index()
