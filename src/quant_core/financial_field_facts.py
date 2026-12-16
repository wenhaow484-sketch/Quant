"""逐字段的历史重建。原始版本和公告证据分别留存，状态只按当时的披露向前推进。"""

from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .financial_factors import FinancialState, available_time, proof_lookup
from .financial_fields import NATIVE, STATEMENTS
from .financial_filing_subjects import previous_release, read, subject_location
from .financial_filing_precision import UNITS, amount_relation, printed_precision
from .financial_notice_scope import resolve_notices
from .financial_warehouse import BALANCE_FIELDS, read_core
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader

EDITION = 'official-field-history-v3'
GOOD_SUBJECT = {'labelled_stock_code', 'prior_confirmed_cover_name'}
BALANCES = {f for f, _, _ in STATEMENTS['balance']}


def prepare_checks(table, subjects, audit_cells=()):
    """逐份文件验证发行人、列和会计范围。保留原来的核对结果及全部未解决的冲突。"""
    documents = {
        (d['symbol'], d['day'], d['source_url'], d['document_sha256']): d for d in subjects['documents']
    }
    valid_subjects = {
        (d['symbol'], d['document_sha256'], d['day'])
        for d in documents.values()
        if d['status'] in GOOD_SUBJECT
    }
    rows = table.astype(object).where(table.notna(), None).to_dict('records')
    signed = {
        (
            r['symbol'],
            r['quarter'],
            r['field'],
            r['day'],
            r['sha256'],
            r['physical_page'],
            r['unit'],
            Decimal(r['amount_cny']),
        )
        for r in audit_cells
    }
    equations = defaultdict(dict)
    for r in rows:
        if (
            r['field'] in ('total_assets', 'total_liabilities', 'total_equity')
            and r['amount_cny'] is not None
        ):
            if not r['independent_conflict'] and not r['evidence_issue']:
                equations[r['document_sha256'], r['report_period'], r['column'], r['original_unit']][
                    r['field']
                ] = r['amount_cny']
    for r in rows:
        r.update(
            v2_reason=r['reason'], v2_admission=r['admission_class'], supplier_version_id=r['version_id']
        )
        if r['amount_cny'] is None:
            continue  # 更正说明和缺报提示不产生独立金额。
        d = documents.get((r['stock_code'], r['disclosure_date'], r['source_url'], r['document_sha256']))
        if not d:
            raise ValueError('字段原件不在冻结文件清单')
        field, unit, col = r['field'], r['original_unit'], r['column']
        r.update(
            filing_period=d['filing_period'],
            document_kind=d['kind'],
            issuer_check=d['status'],
            pdf_received_at=d['received_at'],
            evidence_read_at=d['read_at'],
            original_amount=str(Decimal(str(r['amount_cny'])) / UNITS[unit]) if unit in UNITS else None,
        )
        r['signed_audit_cell'] = (
            r['stock_code'],
            r['report_period'],
            field,
            r['disclosure_date'],
            r['document_sha256'],
            r['pdf_page'],
            unit,
            Decimal(str(r['amount_cny'])),
        ) in signed
        fp = d['filing_period']
        target = fp if col == 'current' else f"{int(fp[:4])-1}q{4 if field in BALANCES else fp[-1]}"
        reason = None
        if d['status'] not in GOOD_SUBJECT:
            reason = d['status']
        elif (
            r.get('prior_basis_document')
            and (r['stock_code'], r['prior_basis_document'], r['prior_basis_disclosure'])
            not in valid_subjects
        ):
            reason = 'prior_basis_issuer_unconfirmed'
        elif (
            col not in ('current', 'comparative')
            or target != r['report_period']
            or unit not in UNITS
            or r['scope'] != 'consolidated'
            or r['currency'] != 'CNY'
            or r['period_basis'] != ('instant' if field in BALANCES else 'ytd')
        ):
            reason = 'incomparable_filing_column'
        elif r['independent_conflict'] or r['evidence_issue']:
            reason = r['evidence_issue'] or 'independent_conflict'
        elif r['reason'] == 'no_supplier_disclosure_version':
            if r['accounting_standard'] != 'PRC_CAS' and not r['signed_audit_cell']:
                reason = 'official_accounting_basis_unconfirmed'
            if field in BALANCE_FIELDS:
                b = equations[r['document_sha256'], r['report_period'], col, unit]
                if len(b) != 3:
                    reason = 'independent_balance_components_missing'
                elif abs(b['total_assets'] - b['total_liabilities'] - b['total_equity']) > (
                    0.031 if unit == '元' else 1.5 * UNITS[unit]
                ):
                    reason = 'independent_balance_identity_failed'
            if not reason:
                r.update(
                    admission_class='B',
                    reason='official_filing_without_supplier_row',
                    version_id='filing-'
                    + fingerprint(
                        [
                            r[k]
                            for k in (
                                'security_id',
                                'report_period',
                                'field',
                                'document_sha256',
                                'pdf_page',
                                'column',
                                'original_amount',
                            )
                        ]
                    ),
                )
        if reason:
            r.update(admission_class='C', reason=reason)
        r['source_type'] = 'official_filing' if r['supplier_version_id'] is None else 'supplier_with_filing'
    return pd.DataFrame(rows)


def canonical_proofs(checks):
    proofs = proof_lookup(checks)
    attach = (
        'stock_code',
        'supplier_version_id',
        'source_type',
        'source_url',
        'original_amount',
        'original_unit',
        'filing_period',
        'column',
        'document_kind',
        'pdf_received_at',
        'evidence_read_at',
        'issuer_check',
        'signed_audit_cell',
        'display_step_cny',
    )
    for r in checks.loc[checks.admission_class.eq('B')].to_dict('records'):
        p = proofs.get((r['version_id'], r['field']), {})
        if p.get('document_sha256') == r['document_sha256'] and p['pdf_page'] == r['pdf_page']:
            p.update({k: r[k] if pd.notna(r.get(k)) else None for k in attach})
            p['pdf_page'] = int(p['pdf_page'])
            p.update(time_precision='date', admission_class='B')
    return proofs


def resolve_fact(prior, last, value, proof, revised, day):
    """相同金额需要相容口径。确认保留既有事实身份，停用后重获证据另开有效区间。"""
    comparable = ('scope', 'currency', 'period_basis', 'field', 'report_period')
    if last:
        old_value, old = last
        if any(proof[k] != old[k] for k in comparable):
            return 'incomparable_revision_basis', 'quarantined'
        standards = {old['accounting_standard'], proof['accounting_standard']}
        # 两份已逐格独立复核的具名报表能证实同一格被改列。未确认的准则仍限制跨报表计算。
        if len(standards) > 1 and not (
            'unspecified' in standards and proof.get('signed_audit_cell') and old.get('signed_audit_cell')
        ):
            return 'incomparable_revision_basis', 'quarantined'
        relation = amount_relation(old_value, old, value, proof)
        if relation == 'unknown_precision':
            return 'display_precision_unconfirmed', 'quarantined'
        if relation in ('equal', 'coarser_confirmation'):
            if isinstance(prior, tuple):
                return (
                    old_value,
                    old
                    | dict(
                        confirmed_on=day,
                        confirmation_document=proof['document_sha256'],
                        confirmation_version=proof['version_id'],
                        confirmation_precision=relation,
                        confirmed_without_supplier=proof['source_type'] == 'official_filing'
                        or old.get('confirmed_without_supplier', False),
                    ),
                ), 'same_value_confirmation'
            action = 'revalidated'
        elif relation == 'precision_refinement':
            action = relation
        elif (
            (proof['document_kind'] == 'corrected_report' and proof['column'] == 'current')
            or revised
            or (proof['column'] == 'comparative' and standards == {'PRC_CAS'})
        ):
            action = 'revision'
        else:
            return 'revision_relation_unconfirmed', 'quarantined'
    else:
        action = 'new_evidence'
    fact_id = fingerprint(
        [proof['version_id'], proof['document_sha256'], proof['field'], proof['report_period'], day]
    )
    origin = proof | dict(
        fact_id=fact_id,
        action=action,
        usable_from=available_time(day).isoformat(),
        supersedes_fact_id=last[1]['fact_id'] if last else None,
    )
    return (value, origin), action


def compile_journal(archive, checks, revised_keys):
    """供应商窗口及原件窗口取并集。每次先处理同日全部来源，再发布唯一的期/字段状态。"""
    proofs = canonical_proofs(checks)
    output = []
    for sid in sorted(set(archive.security_id) | set(checks.security_id)):
        evidence = checks.loc[checks.security_id.eq(sid)]
        history = archive.loc[archive.security_id.eq(sid)]
        raw = dict(iter(history.groupby(['announced_on', 'report_period'], sort=False)))
        groups = dict(
            iter(
                evidence.assign(day=pd.to_datetime(evidence.disclosure_date)).groupby(
                    ['day', 'report_period'], sort=False
                )
            )
        )
        state = FinancialState(fields=list(NATIVE))
        last = {}
        for stamp, period in sorted(raw.keys() | groups.keys()):
            day = stamp.date().isoformat()
            q = pd.Period(period, freq='Q')
            fields = state.periods.setdefault(q, {})
            before = fields.copy()
            batch = raw.get((stamp, period))
            if batch is not None:
                state.apply(period, list(batch.itertuples(index=False)), proofs)
            events = {}
            docs = groups.get((stamp, period))
            if docs is not None:
                for field, sub in docs.groupby('field', sort=False):
                    papers = sub.loc[sub.amount_cny.notna()]
                    ok = papers.loc[papers.admission_class.eq('B')]
                    sources = []
                    for row in ok.itertuples():
                        proof = proofs.get((row.version_id, field), {})
                        if proof.get('document_sha256'):
                            sources.append((float(row.amount_cny), proof))
                    guards = sub.loc[sub.amount_cny.isna()]
                    error = None
                    if batch is not None and batch[field].nunique(dropna=False) > 1:
                        error = 'same_day_field_conflict'
                    elif (
                        papers.independent_conflict.eq(True).any()
                        or papers.loc[
                            papers.issuer_check.isin(GOOD_SUBJECT) & papers.evidence_issue.isna(),
                            'amount_cny',
                        ].nunique()
                        > 1
                        or len({v for v, _ in sources}) > 1
                    ):
                        error = 'same_day_field_conflict'
                    elif guards.reason.eq('unresolved_correction_notice').any():
                        # 只有同份具名修订全文可解除其自身守卫。不替未定位期间的更正推定影响。
                        witnesses = {p['document_sha256'] for _, p in sources}
                        outstanding = guards.loc[guards.reason.eq('unresolved_correction_notice')]
                        complete = {
                            p['document_sha256']
                            for _, p in sources
                            if p['document_kind'] == 'corrected_report' and p['column'] == 'current'
                        }
                        if not (
                            outstanding.notice_resolution.isin(witnesses)
                            | outstanding.document_sha256.isin(complete)
                        ).all():
                            error = 'unresolved_correction_notice'
                    if not error and batch is not None and isinstance(fields.get(field), str) and sources:
                        error = fields[field]
                    if not error and not sources:
                        error = (
                            sorted(set(papers.reason))[0]
                            if len(papers)
                            else (
                                'unresolved_correction_notice'
                                if guards.reason.eq('unresolved_correction_notice').any()
                                else 'missing_supplier_disclosure_version'
                            )
                        )
                    if error:
                        fields[field] = error
                        events[field] = ('quarantined', None)
                        continue
                    value, proof = min(
                        sources,
                        key=lambda x: (
                            x[1]['accounting_standard'] != 'PRC_CAS',
                            x[1]['format'] == 'unverified',
                            x[1]['document_sha256'],
                            x[1]['pdf_page'],
                        ),
                    )
                    revised = (proof['stock_code'], period, field, day) in revised_keys
                    fact, action = resolve_fact(
                        before.get(field), last.get((q, field)), value, proof, revised, day
                    )
                    fields[field] = fact
                    events[field] = (action, proof['version_id'])
                    if isinstance(fact, tuple):
                        last[q, field] = fact
            # 即使所有金额不变，也保留期间及当天原始版本的存在。未知值不进入因子。
            base = dict(security_id=sid, report_period=period, disclosure_date=day)
            output.append(base | dict(field=None, action='period_disclosed'))
            for field, fact in fields.items():
                if field not in events and fact == before.get(field):
                    continue
                action, evidence_version = events.get(field, ('raw_only', None))
                usable = isinstance(fact, tuple)
                if usable and 'fact_id' not in fact[1]:
                    raise ValueError('已用金额缺少逐字段来源')
                output.append(
                    base
                    | dict(
                        field=field,
                        action=action,
                        evidence_version=evidence_version,
                        value=fact[0] if usable else None,
                        status='valid' if usable else fact,
                        source=json.dumps(fact[1], ensure_ascii=False, sort_keys=True) if usable else None,
                    )
                )
    return pd.DataFrame(output)


def field_states(journal, fields):
    state = FinancialState(fields=fields)
    for day, batch in journal.groupby('disclosure_date', sort=True):
        for period, group in batch.groupby('report_period', sort=False):
            q = pd.Period(period, freq='Q')
            target = state.periods.setdefault(q, {})
            state.disclosures[q] = pd.Timestamp(day)
            formats = set()
            for r in group.itertuples(index=False):
                if r.field not in fields:
                    continue
                if r.status == 'valid':
                    proof = json.loads(r.source)
                    target[r.field] = (r.value, proof)
                    if proof['format'] != 'unverified':
                        formats.add(proof['format'])
                else:
                    target[r.field] = r.status
            if formats:
                state.formats[q] = next(iter(formats)) if len(formats) == 1 else 'unverified'
        yield pd.Timestamp(day), state


def field_event_stream(journal):
    from .financial_factors import REQUIRED

    events = []
    for sid, group in journal.groupby('security_id', sort=True):
        first = group.loc[group.status.eq('valid'), 'disclosure_date'].min()
        if pd.isna(first):
            continue
        for day, state in field_states(group, REQUIRED):
            if day >= pd.Timestamp(first):
                events.append(dict(security_id=sid, usable_from=available_time(day), **state.snapshot()))
    return pd.DataFrame(events)


def build_field_core(settings):
    release, base = previous_release(settings)
    reader = FrozenReader(settings)
    _, parts, cells, scope = read_core(settings, reader.file(release['core']))
    subject_path, _ = subject_location(settings, base)
    subject_ref = file_reference(settings, subject_path)
    audit = read(PROJECT_ROOT / 'config/financial_cutoff_audit_release_v1.json')
    scoped = reader.json(audit['delivery_checks'])
    notice_path = PROJECT_ROOT / 'config/financial_notice_scope_v3.json'
    if (
        scoped['result'] != audit['result']
        or reader.json(audit['result'])['raw_receipt']['core'] != release['core']
    ):
        raise ValueError('截止审计与基线不符')
    deps = base['dependencies'] | dict(
        previous_core=release['core'],
        previous_mart=release['mart'],
        previous_coverage=release['coverage'],
        previous_acceptance=release['acceptance'],
        subjects=subject_ref,
        cutoff_audit=audit['result'],
        audit_cells=audit['delivery_checks'],
        field_policy=EDITION,
        notice_policy_sha256=sha256(notice_path),
        field_implementation={
            name: sha256(Path(__file__).with_name(name))
            for name in (
                'financial_field_facts.py',
                'financial_factors.py',
                'financial_filing_subjects.py',
                'financial_notice_scope.py',
                'financial_filing_precision.py',
            )
        },
    )
    root = settings.core / 'financial_field_facts_v3' / fingerprint(deps)
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / 'manifest.json'
    with exclusive_file_lock(root / 'build.lock'):
        if manifest.exists():
            read_core(settings, manifest)
            return manifest
        with duckdb.connect() as con:
            table = con.execute('SELECT * FROM read_parquet(?)', [str(cells)]).df()
            symbols = [i['symbol'] for i in reader.json(deps['campaign'])['issuers']]
            eligible = [
                r[0]
                for r in con.execute(
                    'SELECT DISTINCT security_id FROM read_parquet(?) '
                    'WHERE stock_code IN (SELECT unnest(?))',
                    [str(scope), symbols],
                ).fetchall()
            ]
            if len(set(symbols)) != len(eligible) or not set(table.security_id) <= set(eligible):
                raise ValueError('公告身份与预设公司名单不一致')
            archive = con.execute(
                'SELECT * FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?))', [parts, eligible]
            ).df()
        checked = prepare_checks(table, reader.json(subject_ref), scoped['original_cells'])
        files = reader.json(deps['evidence']['documents'])['files']
        checked = resolve_notices(settings, checked, files, read(notice_path))
        checked = printed_precision(settings, checked, files)
        revised = {
            (r['code'], r['period'], r['field'], r['changed'])
            for r in reader.json(release['acceptance'])['original_restatement_checks']
            if not r.get('isolated')
        }
        journal = compile_journal(archive, checked, revised)
        if journal.duplicated(['security_id', 'report_period', 'field', 'disclosure_date']).any():
            raise ValueError('逐字段状态键重复')
        out = root / ('run-' + uuid.uuid4().hex)
        refs = {}
        for name, data in [('independent_checks', checked), ('field_journal', journal)]:
            path = out / (name + '.parquet')
            parquet_new(data, path)
            refs[name] = file_reference(settings, path)
        json_new(
            manifest,
            base
            | refs
            | dict(
                edition=EDITION,
                created_at=utc_now(),
                dependencies=deps,
                field_actions=journal.action.value_counts().to_dict(),
                reconciliation=checked.reason.value_counts().to_dict(),
            ),
        )
    return manifest
