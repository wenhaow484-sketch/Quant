"""以冻结的原公告单元格和截短的真实历史检验新字段账本及其 Mart。"""

from decimal import Decimal
import json
from pathlib import Path

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .financial_acceptance import audit_calculations, independent_ratio
from .financial_factors import available_time, Missing
from .financial_field_facts import compile_journal, field_states, field_event_stream
from .financial_filing_subjects import read
from .financial_page_checks import page_sample
from .financial_warehouse import read_core
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .replay_inputs import FrozenReader


def check_audited_cells(journal, checks, cells, cases):
    groups = {
        (c['symbol'], c['quarter'], c['field'], e['day'], e['pdf_sha256']): e['event']
        for c in cases
        for e in c['events']
    }
    results = []
    for cell in cells:
        code, period, field, day, digest = (cell[k] for k in ('symbol', 'quarter', 'field', 'day', 'sha256'))
        kind = groups.pop((code, period, field, day, digest))
        support = checks.loc[
            checks.stock_code.eq(code)
            & checks.report_period.eq(period)
            & checks.field.eq(field)
            & checks.document_sha256.eq(digest)
            & checks.pdf_page.eq(cell['physical_page'])
            & checks.disclosure_date.eq(day)
            & checks.admission_class.eq('B')
        ]
        if len(support) != 1 or not support.iloc[0].signed_audit_cell:
            raise ValueError(f'原公告页码、金额或核准关系不符 {code} {period} {day}')
        source = support.iloc[0]
        events = journal.loc[
            journal.security_id.eq(source.security_id)
            & journal.report_period.eq(period)
            & journal.field.eq(field)
        ].sort_values('disclosure_date')
        start = available_time(day)
        clock = events.disclosure_date.map(available_time)
        before, after = events.loc[clock < start], events.loc[clock <= start]
        old = before.iloc[-1] if len(before) else None
        old_proof = json.loads(old.source) if old is not None and old.status == 'valid' else None
        now = after.iloc[-1]
        if (
            now.disclosure_date != day
            or now.status != 'valid'
            or Decimal(str(now.value)) != Decimal(cell['amount_cny'])
        ):
            raise ValueError(f'时点值未重现 {code} {field} {day}: {now.status}')
        p = json.loads(now.source)
        if kind == 'first':
            ok = old_proof is None and now.action == 'new_evidence' and p['usable_from'] == start.isoformat()
        elif kind == 'unchanged_comparative':
            ok = (
                old_proof is not None
                and old.value == now.value
                and now.action == 'same_value_confirmation'
                and old_proof['fact_id'] == p['fact_id']
                and old_proof['usable_from'] == p['usable_from']
                and p['confirmed_on'] == day
            )
        else:
            ok = (
                old_proof is not None
                and old.value != now.value
                and now.action == 'revision'
                and p['supersedes_fact_id'] == old_proof['fact_id']
                and p['usable_from'] == start.isoformat()
            )
        if not ok:
            raise ValueError(f'事件前后状态错误 {code} {period} {field} {day} {kind} {now.action}')
        results.append(
            dict(
                symbol=code,
                period=period,
                field=field,
                day=day,
                event=kind,
                action=now.action,
                pdf_sha256=digest,
                page=cell['physical_page'],
                source_type=source.source_type,
                before=old_proof and old_proof['fact_id'],
                after=p['fact_id'],
                status='matched',
            )
        )
    if groups:
        raise ValueError('预设案例缺少原公告单元格')
    return results


def verify_field_history(settings, mart_path, mart, event_path):
    reader = FrozenReader(settings)
    core, parts, cells, _ = read_core(settings, reader.file(mart['dependencies']['core']))
    deps = core['dependencies']
    with duckdb.connect(config={'threads': 2}) as con:

        def table(path):
            return con.execute('SELECT * FROM read_parquet(?)', [str(path)]).df()

        journal = table(reader.file(core['field_journal']))
        checks, events = table(cells), table(event_path)
        archive = con.execute(
            'SELECT * FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?))',
            [parts, sorted(checks.security_id.unique())],
        ).df()
    official = checks.loc[checks.admission_class.eq('B') & checks.source_type.eq('official_filing')]
    if (
        official.empty
        or official.supplier_version_id.notna().any()
        or official.native_amount.notna().any()
        or official[['original_amount', 'original_unit', 'source_url', 'pdf_page', 'evidence_read_at']]
        .isna()
        .any()
        .any()
    ):
        raise ValueError('公告独立来源不完整或混入供应商身份')
    keys = ['security_id', 'report_period', 'disclosure_date']
    absence = official.loc[official.reason.eq('official_filing_without_supplier_row'), keys]
    raw_dates = archive.assign(disclosure_date=archive.announced_on.dt.strftime('%Y-%m-%d'))[keys]
    if not absence.merge(raw_dates.drop_duplicates(), on=keys).empty:
        raise ValueError('标为供应商缺行的日期实际有财报版本')
    coarser = []
    confirmation = journal.loc[journal.action.eq('same_value_confirmation')]
    proof_keys = ['version_id', 'field', 'document_sha256']
    support = checks.loc[checks.admission_class.eq('B')].drop_duplicates(proof_keys).set_index(proof_keys)
    for e in confirmation.itertuples():
        p = json.loads(e.source)
        if p.get('confirmation_precision') != 'coarser_confirmation':
            continue
        cell = support.loc[(e.evidence_version, e.field, p['confirmation_document'])]
        offset = abs(Decimal(str(e.value)) - Decimal(str(cell.amount_cny)))
        if not (0 < offset < Decimal(cell.display_step_cny) / 2 and p['disclosure_date'] < e.disclosure_date):
            raise ValueError('较粗精度的复列越过原公告显示精度或刷新了首次披露')
        coarser.append(
            dict(
                field=e.field,
                period=e.report_period,
                day=e.disclosure_date,
                original_unit=cell.original_unit,
                pdf_page=int(cell.pdf_page),
                pdf_sha256=p['confirmation_document'],
            )
        )
    pub = (
        journal.loc[journal.status.eq('valid')]
        .groupby('security_id')
        .disclosure_date.min()
        .map(available_time)
    )
    first = events.groupby('security_id').usable_from.min().dt.tz_convert('Asia/Shanghai')
    if not first.index.equals(pub.index) or not first.eq(pub).all():
        raise ValueError('首次字段证据之前出现事件')
    if any(
        not g.report_period.is_monotonic_increasing
        for _, g in events.sort_values('usable_from').groupby('security_id')
    ):
        raise ValueError('补报旧期使最新期间倒退')
    plan = PROJECT_ROOT / 'config/financial_cutoff_audit_v1.json'
    cases = check_audited_cells(
        journal, checks, reader.json(deps['audit_cells'])['original_cells'], read(plan)['cases']
    )
    day = '2024-04-03'
    previous = reader.json(deps['previous_acceptance'])
    revised = {
        (r['code'], r['period'], r['field'], r['changed'])
        for r in previous['original_restatement_checks']
        if not r.get('isolated') and r['changed'] < day
    }
    prefix = compile_journal(
        archive.loc[archive.announced_on.lt(day)], checks.loc[checks.disclosure_date.lt(day)], revised
    )
    past = journal.loc[journal.disclosure_date.lt(day)].reset_index(drop=True)
    pd.testing.assert_frame_equal(past, prefix[past.columns], check_dtype=False, check_exact=True)
    before_events = field_event_stream(prefix)
    frozen = events.loc[events.usable_from < available_time(day)].reset_index(drop=True)
    for frame in (frozen, before_events):
        frame['usable_from'] = pd.to_datetime(frame.usable_from, utc=True).astype('datetime64[us, UTC]')
        for col in frame.columns:
            if col.endswith('_last_disclosure') or col in ('report_end', 'report_disclosed_on'):
                frame[col] = pd.to_datetime(frame[col]).astype('datetime64[us]')
    pd.testing.assert_frame_equal(frozen, before_events[frozen.columns], check_dtype=False, check_exact=True)
    quarter_checks = []
    for target in reader.json(deps['evidence']['observations'])['independent_single_quarters']:
        sid = checks.loc[checks.stock_code.eq(target['stock_code']), 'security_id'].iloc[0]
        subset = journal.loc[journal.security_id.eq(sid) & journal.disclosure_date.le(target['announcement'])]
        for _, state in field_states(subset, [target['field']]):
            pass
        try:
            actual = state.single_quarter(target['field'], pd.Period(target['quarter'], freq='Q'))
            if abs(actual - target['amount_cny']) > 0.031:
                raise ValueError('独立单季累计差分不符')
            status = 'matched'
        except Missing as exc:
            status = str(exc)
        quarter_checks.append(dict(quarter=target['quarter'], field=target['field'], status=status))
    direct = page_sample(
        settings, reader.json(deps['evidence']['documents']), events, checks, independent_ratio
    )
    report = dict(
        kind='financial_field_acceptance_v3',
        mart=file_reference(settings, mart_path),
        original_cell_boundaries=cases,
        official_cells=len(official),
        verified_supplier_absent_cells=len(absence),
        coarser_confirmations=coarser,
        actual_prospective_records=0,
        first_admission_boundary_verified_securities=len(first),
        independent_single_quarters=quarter_checks,
        future_append_unchanged=dict(
            before_disclosure=day, fields=len(past), events=len(frozen), issuers=frozen.security_id.nunique()
        ),
        independent_factors=audit_calculations(events, checks),
        independent_pdf_engine=direct,
        audit_plan_sha256=sha256(plan),
        implementation={
            name: sha256(Path(__file__).with_name(name))
            for name in (
                'financial_field_acceptance.py',
                'financial_acceptance.py',
                'financial_page_checks.py',
            )
        },
    )
    root = settings.reports / 'financial_field_acceptance_v3' / mart_path.parent.name
    root.mkdir(parents=True, exist_ok=True)
    path = root / (fingerprint([report['implementation'], direct.get('engine'), sha256(plan)]) + '.json')
    with exclusive_file_lock(root / 'verify.lock'):
        if path.exists():
            if read(path) != report:
                raise ValueError('已有验收与重算结果不同')
        else:
            json_new(path, report)
    return path
