"""复用冻结的全版本分区，独立发布扩展证据及被隔离的更正。"""

import json
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .financial_warehouse import BALANCE_FIELDS, evidence_index, reconcile, read_core
from .financial_filing_audit import verify_selection
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader


def discrepancy(row, alternatives):
    if row['reason'] != 'amount_mismatch':
        return row['reason']
    supplied, independent = row['native_amount'], row['amount_cny']
    if abs(supplied + independent) <= 0.011:
        return 'opposite_sign_observed'
    if any(abs(supplied - independent * x) <= 0.011 for x in (1000, 10000, 1000000, 0.001, 0.0001, 0.000001)):
        return 'unit_scale_candidate'
    if any(abs(v - independent) <= 0.011 for v in alternatives):
        return 'different_supplier_version_matches_amount'
    return 'amount_difference_unresolved'


def extend_core(settings, base_path, evidence_path):
    base, parts, base_cells, scope_path = read_core(settings, base_path)
    by_report, proof = evidence_index(settings, evidence_path)
    source = json.loads(evidence_path.read_text(encoding='utf8'))
    reader = FrozenReader(settings)
    audit = reader.json(source['parse_audit'])
    inventory = reader.json(source['dependencies']['inventory'])
    plan = reader.json(inventory['plan'])
    if (
        plan['baseline'] != file_reference(settings, base_path)
        or source['dependencies']['baseline'] != base['dependencies']['evidence']
    ):
        raise ValueError('扩展证据未绑定指定基线')
    audit_selection = verify_selection(settings, inventory, plan)
    deps = base['dependencies'] | dict(
        base_core=file_reference(settings, base_path),
        evidence=proof,
        campaign=source['dependencies']['inventory'],
        parse_audit=source['parse_audit'],
        selection_audit_sha256=fingerprint(audit_selection),
        evidence_implementation={
            name: sha256(Path(__file__).with_name(name))
            for name in ('financial_evidence_core.py', 'financial_warehouse.py', 'financial_filing_audit.py')
        },
    )
    root = settings.core / 'financial_evidence_v2' / fingerprint(deps)
    root.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(root / 'build.lock'):
        manifest = root / 'manifest.json'
        if manifest.is_file():
            read_core(settings, manifest)
            return manifest
        with duckdb.connect() as con:
            prior_admitted = set(
                con.execute(
                    "SELECT version_id,field,document_sha256,pdf_page FROM read_parquet(?) WHERE admission_class='B'",
                    [str(base_cells)],
                ).fetchall()
            )
            ids = dict(
                con.execute(
                    'SELECT stock_code,security_id FROM read_parquet(?)', [str(scope_path)]
                ).fetchall()
            )
            codes = {k[0] for k in by_report} | {g['symbol'] for g in audit['correction_guards']}
            history = con.execute(
                'SELECT * FROM read_parquet(?) WHERE stock_code IN (SELECT unnest(?))', [parts, sorted(codes)]
            ).df()
        cells = reconcile(history, by_report)
        # 对扩大范围的资产证据，另用同一份原件、相同期间的三项独立金额核算恒等式。
        balances = {}
        for facts in by_report.values():
            for f in facts:
                if (
                    f['field'] in ('total_assets', 'total_liabilities', 'total_equity')
                    and not f['independent_conflict']
                    and not f.get('evidence_issue')
                ):
                    balances.setdefault((f['document_sha256'], f['report_period']), {})[f['field']] = f[
                        'amount_cny'
                    ]
        for c in cells:
            if c['field'] not in BALANCE_FIELDS:
                continue
            b = balances.get((c['document_sha256'], c['report_period']), {})
            unit = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000}[c['original_unit']]
            tolerance = 0.031 if unit == 1 else 1.5 * unit
            if len(b) != 3:
                identity = 'independent_balance_components_missing'
            elif abs(b['total_assets'] - b['total_liabilities'] - b['total_equity']) > tolerance:
                identity = 'independent_balance_identity_failed'
            else:
                identity = 'pass'
            c['independent_balance_identity'] = identity
            legacy = (c['version_id'], c['field'], c['document_sha256'], c['pdf_page']) in prior_admitted
            if identity == 'independent_balance_components_missing' and legacy:
                c['independent_balance_identity'] = 'legacy_field_evidence_without_full_equation'
            elif identity != 'pass' and c['admission_class'] == 'B':
                c.update(reason=identity, admission_class='C')
        versions = set(
            map(
                tuple,
                history[['stock_code', 'report_period', 'announced_on']].itertuples(index=False, name=None),
            )
        )
        for key, facts in by_report.items():
            if key in versions:
                continue
            for f in facts:
                cells.append(
                    dict(
                        **f,
                        security_id=ids.get(key[0]),
                        version_id=None,
                        native_amount=None,
                        admission_class='C',
                        reason=(
                            'no_supplier_disclosure_version' if key[0] in ids else 'outside_requested_scope'
                        )
                    )
                )
        admitted = {
            (r['stock_code'], r['report_period'], r['disclosure_date'], r['field'])
            for r in cells
            if r['admission_class'] == 'B'
        }
        for guard in audit['correction_guards']:
            day = pd.Timestamp(guard['day'])
            code = guard['symbol']
            periods = (
                guard['periods']
                or history.loc[
                    history.stock_code.eq(code) & history.announced_on.le(day), 'report_period'
                ].unique()
            )
            for q in periods:
                if pd.Period(q, freq='Q').end_time.normalize() > day:
                    continue
                exists = (code, q, day) in versions
                if exists and guard.get('only_if_version_absent'):
                    continue
                for field in guard['fields']:
                    if (code, q, guard['day'], field) in admitted:
                        continue
                    reason = (
                        'no_supplier_disclosure_version'
                        if guard.get('only_if_version_absent')
                        else 'unresolved_correction_notice'
                    )
                    cells.append(
                        dict(
                            stock_code=code,
                            security_id=ids[code],
                            report_period=q,
                            field=field,
                            disclosure_date=guard['day'],
                            document_sha256=guard['sha256'],
                            source_url=guard['url'],
                            version_id=None,
                            native_amount=None,
                            amount_cny=None,
                            reason=reason,
                            admission_class='C',
                        )
                    )
        history_by_period = dict(iter(history.groupby(['stock_code', 'report_period'])))
        for c in cells:
            alternatives = []
            if c['reason'] == 'amount_mismatch':
                alternatives = history_by_period[c['stock_code'], c['report_period']][c['field']].dropna()
            c['discrepancy'] = discrepancy(c, alternatives)
        table = pd.DataFrame(cells).drop_duplicates()
        path = root / ('field_checks-' + uuid.uuid4().hex + '.parquet')
        parquet_new(table, path)
        json_new(
            manifest,
            base
            | dict(
                created_at=utc_now(),
                edition='continuous-field-evidence-v2',
                dependencies=deps,
                selection_verification=audit_selection,
                independent_checks=file_reference(settings, path),
                reconciliation=table.reason.value_counts().to_dict(),
            ),
        )
        return manifest
