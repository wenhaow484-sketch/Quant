"""不可变财报候选 Core 与逐字段的独立历史准入。Raw 及旧 Mart 均不改写。"""

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import uuid

import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import within_root
from .financial_collection import (
    HistoricalScope,
    bind_collection,
    bulk_tasks,
    check_pilot,
    collection_frames,
    multiset,
)
from .financial_fields import KEYS, NATIVE, STATEMENTS
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader

RULE = 'disclosure-date-next-calendar-day-shanghai-B-field-v1'
BALANCE_FIELDS = {'total_assets', 'total_liabilities', 'total_equity', 'parent_equity'}


def standardize(frame, item, identities):
    out = frame.rename(
        columns={
            'symbol': 'stock_code',
            'quarter': 'report_period',
            'date': 'announced_on',
            **{v: k for k, v in NATIVE.items()},
        }
    ).reset_index(drop=True)
    out['security_id'] = out.stock_code.map(identities)
    if out.security_id.isna().any():
        raise ValueError('财报代码无冻结身份')
    out['announced_on'] = pd.to_datetime(out.announced_on, format='%Y%m%d')
    out['report_end'] = pd.PeriodIndex(out.report_period, freq='Q').end_time.normalize()
    for col in NATIVE:
        out[col] = pd.to_numeric(out[col], errors='raise').astype(float)
        if np.isinf(out[col]).any():
            raise ValueError(f'财报列非有限值 {col}')
    # 使用报表内容而非行次序区分版本。Raw 中仍保留原类型、重复次数和原行序。
    hashes = []
    for row in out[list(NATIVE)].itertuples(index=False, name=None):
        payload = json.dumps([None if pd.isna(v) else v for v in row], separators=(',', ':'), allow_nan=False)
        hashes.append(hashlib.sha256(payload.encode()).hexdigest())
    out['content_sha256'] = hashes
    out['version_id'] = [
        fingerprint([s, q, str(d.date()), int(a), h])
        for s, q, d, a, h in out[
            ['stock_code', 'report_period', 'announced_on', 'if_adjusted', 'content_sha256']
        ].itertuples(index=False, name=None)
    ]
    out['raw_batch_id'] = item['record']['batch_id']
    out['raw_ordinal'] = np.arange(len(out))
    out['retrieved_at'] = pd.to_datetime(item['fetched_at'], utc=True)
    out['source_method'] = 'pandadata.get_fina_reports'
    out['time_precision'] = 'date'
    out['scope'] = 'unverified_unless_field_evidence'
    out['statement_package'] = 'balance_instant_income_and_cashflow_ytd_candidates'
    out['reported_unit'] = 'unspecified_by_supplier'
    out['reported_currency'] = 'unspecified_by_supplier'
    out['accounting_standard'] = 'unspecified_by_supplier'
    out['admission_class'] = 'C'
    delta = out.total_assets - out.total_liabilities - out.total_equity
    out['balance_residual_native'] = delta
    out['balance_check'] = np.select(
        [delta.isna(), delta.abs() <= 0.031], ['missing', 'pass'], default='fail'
    )
    return out


def evidence_index(settings, evidence_path):
    source = json.loads(evidence_path.read_text(encoding='utf-8'))
    manifest = evidence_path.with_name(source.get('documents_file', 'documents.json'))
    if (
        source['kind'] != 'independent_consolidated_filing_cells_v1'
        or sha256(manifest) != source['documents_sha256']
    ):
        raise ValueError('独立证据未绑定原公告')
    docs = {}
    documents = json.loads(manifest.read_text(encoding='utf-8'))
    for d in documents['files']:
        if documents.get('file_root') == 'warehouse':
            path = within_root(settings.warehouse, d['file'])
            if not path.is_relative_to(settings.reports) or path.suffix.lower() != '.pdf':
                raise ValueError('公告证据必须位于报告目录')
        else:
            path = within_root(manifest.parent, d['file'])
            if path.parent != manifest.parent.resolve():
                raise ValueError('公告引用越过样本目录')
        if sha256(path) != d['sha256']:
            raise ValueError('原公告丢失或哈希不符')
        docs[(d['symbol'], d['announced_on'], d['url'], d['sha256'])] = d
    by_report = defaultdict(list)
    balances={field for field,_,_ in STATEMENTS['balance']}
    for fact in source['observations']:
        ident = fact['stock_code'], fact['disclosure_date'], fact['source_url'], fact['document_sha256']
        if (
            ident not in docs
            or fact['field'] not in NATIVE
            or fact['scope'] != 'consolidated'
            or fact['currency'] != 'CNY'
            or fact['period_basis'] != ('instant' if fact['field'] in balances else 'ytd')
            or pd.Period(fact['report_period'],freq='Q').end_time.date()>pd.Timestamp(ident[1]).date()
            or not np.isfinite(fact['amount_cny'])
        ):
            raise ValueError('公告对账来源、会计范围或金额异常')
        by_report[(ident[0], fact['report_period'], pd.Timestamp(ident[1]))].append(fact)
    for facts in by_report.values():
        amounts = defaultdict(set)
        for f in facts:
            if not f.get('evidence_issue'):
                amounts[f['field']].add(f['amount_cny'])
        for f in facts:
            f['independent_conflict'] = len(amounts[f['field']]) > 1
    return by_report, dict(
        observations=file_reference(settings, evidence_path),
        documents=file_reference(settings, manifest),
        extractor_sha256=source['extractor_sha256'],
    )


def reconcile(frame, evidence):
    cells = []
    for row in frame.itertuples(index=False):
        for fact in evidence.get((row.stock_code, row.report_period, row.announced_on), ()):
            value = getattr(row, fact['field'])
            if fact.get('evidence_issue'):
                reason=fact['evidence_issue']
            elif fact['independent_conflict']:
                reason = 'independent_conflict'
            elif pd.isna(value):
                reason = 'supplier_missing'
            elif abs(value - fact['amount_cny']) > 0.011:
                reason = 'amount_mismatch'
            elif fact['field'] in BALANCE_FIELDS and row.balance_check == 'fail':
                reason = 'balance_identity_failed'
            else:
                reason = 'matched'
            cells.append(
                dict(
                    **fact,
                    security_id=row.security_id,
                    version_id=row.version_id,
                    native_amount=value,
                    reason=reason,
                    admission_class='B' if reason == 'matched' else 'C',
                )
            )
    return cells


def verified_groups(settings, path, tasks):
    stream = iter(collection_frames(settings, path, tasks))
    for item, detail in stream:
        if '_keys' in item['task']['id']:
            raise ValueError('财报拆分顺序错误')
        expected = multiset(detail, KEYS)
        check = Counter()
        group = item['task']['params']['symbol']
        for i in range(min(len(group), 2)):
            witness, keys = next(stream)
            if witness['task']['id'] != item['task']['id'] + f'_keys{i}':
                raise ValueError('财报拆分任务不对应')
            check.update(multiset(keys, KEYS))
        if expected != check:
            raise ValueError(f"批量与独立拆分的版本键/行数不一致: {item['task']['id']}")
        yield item, detail


def build_core(settings, collection_path, evidence_path, progress=print):
    scope = HistoricalScope(settings)
    collection_path = bind_collection(settings, collection_path)
    receipt = json.loads(collection_path.read_text(encoding='utf-8'))
    if (
        receipt['kind'] != 'financial_collection_v1'
        or receipt['inputs'] != scope.inputs
        or receipt['scope_codes'] != len(scope.codes)
    ):
        raise ValueError('财报采集与冻结池不匹配')
    reader = FrozenReader(settings)
    check_pilot(settings, reader.file(receipt['pilot']), receipt['cutoff'])
    reader.file(receipt['capacity'])
    tasks = bulk_tasks(scope.codes, receipt['first'], receipt['cutoff'], receipt['batch_size'])
    evidence, proof = evidence_index(settings, evidence_path)
    dependencies = dict(
        collection=file_reference(settings, collection_path),
        evidence=proof,
        policy=RULE,
        implementation={
            n: sha256(Path(__file__).with_name(n))
            for n in (
                'financial_warehouse.py',
                'financial_collection.py',
                'financial_fields.py',
                'reference_quality.py',
            )
        },
    )
    directory = settings.core / 'financial_reports_v1' / fingerprint(dependencies)
    directory.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(directory / 'build.lock'):
        manifest = directory / 'manifest.json'
        if manifest.exists():
            read_core(settings, manifest)
            return manifest
        # 中断的运行留档；新运行不复用未完成分区。Raw 始终可校验复用。
        run = directory / ('run-' + uuid.uuid4().hex)
        run.mkdir()
        identities = scope.identities.set_index('stock_code').security_id.to_dict()
        cells, partitions, chunks, coverage_tables, seen = [], [], [], [], set()
        window = None

        def save_window():
            if not chunks:
                return
            frame = pd.concat(chunks, ignore_index=True)
            key = ['security_id', 'report_period', 'announced_on']
            frame['same_day_contents'] = frame.groupby(key).content_sha256.transform('nunique')
            cells.extend(reconcile(frame, evidence))
            path = run / (window + '.parquet')
            parquet_new(frame, path)
            start, end = window.split('_')
            periods = pd.period_range(start, end, freq='Q').astype(str).str.lower()
            grid = pd.MultiIndex.from_product([scope.codes, periods], names=['stock_code', 'report_period'])
            measured = frame.groupby(['stock_code', 'report_period']).agg(
                raw_rows=('version_id', 'size'),
                versions=('version_id', 'nunique'),
                first_disclosure=('announced_on', 'min'),
                last_disclosure=('announced_on', 'max'),
            )
            counts = measured.reindex(grid).reset_index()
            counts[['raw_rows', 'versions']] = counts[['raw_rows', 'versions']].fillna(0).astype('int64')
            counts['security_id'] = counts.stock_code.map(identities)
            counts['status'] = np.where(counts.raw_rows.gt(0), 'observed', 'no_return_for_requested_key')
            coverage_tables.append(counts)
            partitions.append(
                dict(
                    file=file_reference(settings, path),
                    window=window,
                    rows=len(frame),
                    versions=frame.version_id.nunique(),
                    symbol_periods=frame[['stock_code', 'report_period']].drop_duplicates().shape[0],
                    same_day_conflicts=frame.loc[frame.same_day_contents.gt(1), key]
                    .drop_duplicates()
                    .shape[0],
                    exact_duplicates=int(frame.version_id.duplicated().sum()),
                    balance=frame.balance_check.value_counts().to_dict(),
                    field_nonnull=frame[list(NATIVE)].count().to_dict(),
                    periods=sorted(frame.report_period.unique().tolist()),
                )
            )
            seen.update(frame.stock_code)
            chunks.clear()
            progress(f'{window}: {len(frame)} financial rows')

        for item, detail in verified_groups(settings, reader.file(receipt['collection']), tasks):
            params = item['task']['params']
            next_window = params['start_quarter'] + '_' + params['end_quarter']
            if window != next_window:
                save_window()
                window = next_window
            chunks.append(standardize(detail, item, identities))
        save_window()
        if not cells:
            raise ValueError('未能连接任何原公告证据，不发布准入版本')
        paired = {(c['stock_code'], c['report_period'], pd.Timestamp(c['disclosure_date'])) for c in cells}
        for key, facts in evidence.items():
            if key in paired:
                continue
            sid = identities.get(key[0])
            for f in facts:
                cells.append(
                    dict(
                        **f,
                        security_id=sid,
                        version_id=None,
                        native_amount=None,
                        reason='no_supplier_disclosure_version' if sid else 'outside_requested_scope',
                        admission_class='C',
                    )
                )
        cell_table = pd.DataFrame(cells).drop_duplicates()
        cell_path, scope_path = run / 'disclosure_checks.parquet', run / 'historical_scope.parquet'
        coverage_path = run / 'period_coverage.parquet'
        parquet_new(cell_table, cell_path)
        parquet_new(pd.concat(coverage_tables, ignore_index=True), coverage_path)
        parquet_new(
            scope.identities.assign(report_returned=scope.identities.stock_code.isin(seen)), scope_path
        )
        json_new(
            manifest,
            dict(
                kind='financial_core_v1',
                status='complete',
                created_at=utc_now(),
                research_ready=False,
                dependencies=dependencies,
                inputs=scope.inputs,
                first=receipt['first'],
                cutoff=receipt['cutoff'],
                partitions=partitions,
                independent_checks=file_reference(settings, cell_path),
                historical_scope=file_reference(settings, scope_path),
                requested_codes=len(scope.codes),
                returned_codes=len(seen),
                period_coverage=file_reference(settings, coverage_path),
                requested_identities=scope.identities.security_id.nunique(),
                returned_identities=len({identities[s] for s in seen}),
                detail_batches=len([t for t in tasks if '_keys' not in t['id']]),
                independent_key_batches=sum('_keys' in t['id'] for t in tasks),
                reconciliation=cell_table.reason.value_counts().to_dict(),
                class_a_records=0,
            ),
        )
        return manifest


def read_core(settings, path):
    reader = FrozenReader(settings)
    manifest = reader.json(file_reference(settings, path))
    if (
        manifest['kind'] != 'financial_core_v1'
        or manifest['status'] != 'complete'
        or manifest['research_ready'] is not False
    ):
        raise ValueError('财报版本尚未通过结构发布')
    if path.parent.name != fingerprint(manifest['dependencies']):
        raise ValueError('财报来源指纹不符')
    reader.file(manifest['dependencies']['collection'])
    reader.file(manifest['dependencies']['evidence']['observations'])
    reader.file(manifest['dependencies']['evidence']['documents'])
    if manifest.get('edition') in ('continuous-field-evidence-v2','official-field-history-v3'):
        if fingerprint(manifest['selection_verification'])!=manifest['dependencies']['selection_audit_sha256']:
            raise ValueError('公告目录抽取核验指纹不符')
        for key in ('base_core','campaign','parse_audit'):
            reader.file(manifest['dependencies'][key])
    if manifest.get('edition')=='official-field-history-v3':
        for key in ('previous_core','previous_mart','previous_coverage','previous_acceptance','subjects',
                    'cutoff_audit','audit_cells'):
            reader.file(manifest['dependencies'][key])
        reader.file(manifest['field_journal'])
    reader.file(manifest['period_coverage'])
    parts = [str(reader.file(p['file'])) for p in manifest['partitions']]
    return (
        manifest,
        parts,
        reader.file(manifest['independent_checks']),
        reader.file(manifest['historical_scope']),
    )
