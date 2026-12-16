"""官方终止上市名录反向筛查。名录口径不直接用来修订价格或状态。"""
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


def screen_exchange_lists(settings, acceptance, audit_ref, evidence_ref):
    audit = read_json_reference(settings, audit_ref)
    evidence = read_json_reference(settings, evidence_ref)
    if (audit['policy'] != 'shsz-identity-audit-v1' or audit['acceptance'] != acceptance
            or evidence['kind'] != 'exchange-lifecycle-screening-v1'):
        raise ValueError('名录筛查来源类型或历史版本不符')
    events = pd.DataFrame(evidence['facts'])
    if (not events.stock_code.map(lambda code: bool(CODE.fullmatch(code))).all()
            or not events.kind.isin(['listed', 'delisted']).all()
            or events.duplicated(['stock_code', 'kind', 'date']).any()):
        raise ValueError('名录筛查业务键非法')
    documents = {row['document']['path']: row for row in events.official}
    for document in documents.values():
        official_evidence(settings, document)
    code_month = audit['artifacts']['code_month']
    path = within_root(settings.warehouse, code_month['path'])
    if sha256(path) != code_month['sha256']:
        raise ValueError('候选代码首末日期来源哈希不符')
    with duckdb.connect() as con:
        spans = con.execute('''SELECT stock_code,min(first_seen) first_seen,max(last_seen) last_seen
                              FROM read_parquet(?) GROUP BY stock_code''', [str(path)]).df()
    matches = compare_spans(spans, events)
    conflicts = matches.loc[matches.before_listed | matches.on_or_after_delisted | matches.competing_dates]
    root = within_root(settings.warehouse, 'reports/identity_exchange_screen_v1')
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=root))
    artifact = directory / 'exchange_comparison.parquet'
    parquet_new(matches, artifact)
    delisted = matches.loc[matches.kind.eq('delisted')]
    result = directory / 'screen.json'
    json_new(result, {'kind':'identity_exchange_screen_v1', 'audit':audit_ref, 'evidence':evidence_ref,
        'artifact':file_reference(settings, artifact), 'research_ready':False,
        'documents':len(documents), 'facts':len(matches), 'delisted_codes':int(delisted.stock_code.nunique()),
        'delisted_codes_missing_from_pool':int(delisted.loc[delisted.first_seen.isna(), 'stock_code'].nunique()),
        'codes_before_listing_or_after_delisting':int(matches.loc[
            matches.before_listed | matches.on_or_after_delisted, 'stock_code'].nunique()),
        'codes_with_competing_dates':int(conflicts.loc[conflicts.competing_dates, 'stock_code'].nunique())})
    return result


def compare_spans(spans, events):
    result = events.merge(spans, on='stock_code', how='left', validate='many_to_one')
    date = pd.to_datetime(result.date, format='%Y-%m-%d', errors='raise')
    result['before_listed'] = result.kind.eq('listed') & result.first_seen.lt(date)
    result['on_or_after_delisted'] = result.kind.eq('delisted') & result.last_seen.ge(date)
    result['competing_dates'] = result.groupby(['stock_code', 'kind']).date.transform('nunique').gt(1)
    return result.sort_values(['stock_code','kind','date']).reset_index(drop=True)
