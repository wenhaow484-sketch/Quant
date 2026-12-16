"""从原公告比较列独立复算已发布特征，并验证真实历史的披露边界。"""

import json
import math
from pathlib import Path

import duckdb
import pandas as pd

from .config import within_root
from .financial_collection import HistoricalScope
from .financial_factors import FACTORS, FinancialState, Missing, disclosed_states, event_stream, proof_lookup
from .financial_fields import NATIVE
from .financial_mart import read_mart
from .financial_warehouse import read_core
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference


def independent_ratio(factor, period, sources, amounts):
    """只从PDF页的当期/比较列取数，与事件计算器没有共用累计或平均函数。"""
    values = {
        (p['field'], p['report_period']): amounts[
            (p['version_id'], p['field'], p['document_sha256'], p['pdf_page'])
        ]
        for p in sources
    }
    year, quarter = int(period[:4]), int(period[-1])

    def flow(field, y):
        if quarter == 4:
            return values[field, f'{y}q4']
        trailing_prior = values[field, f'{y-1}q4'] - values[field, f'{y-1}q{quarter}']
        return trailing_prior + values[field, f'{y}q{quarter}']

    def balance(field, y):
        return values[field, f'{y}q{quarter}']

    ratios = {
        'net_profit_to_assets_ttm': ('net_profit', 'total_assets'),
        'operating_cash_to_assets_ttm': ('operating_cashflow', 'total_assets'),
        'parent_roe_ttm': ('parent_profit', 'parent_equity'),
    }
    if factor in ratios:
        f, b = ratios[factor]
        return 2 * flow(f, year) / (balance(b, year - 1) + balance(b, year))
    if factor == 'revenue_growth_ttm':
        return (flow('revenue', year) - flow('revenue', year - 1)) / flow('revenue', year - 1)
    if factor == 'gross_margin_ttm':
        return 1 - flow('operating_cost', year) / flow('revenue', year)
    return balance('total_liabilities', year) / balance('total_assets', year)


def audit_calculations(events, checks):
    proof = checks.loc[checks.admission_class.eq('B')]
    amounts = {
        (r.version_id, r.field, r.document_sha256, r.pdf_page): r.amount_cny for r in proof.itertuples()
    }
    counts = {}
    for factor in FACTORS:
        verified = events.loc[events[factor].notna()]
        observed = set()
        maximum = 0.0
        for period, actual, sources, usable in verified[['report_period', factor, factor + '_sources','usable_from']].itertuples(
            index=False, name=None
        ):
            if (period, actual, sources) in observed:
                continue
            origins=json.loads(sources)
            if any(p['scope']!='consolidated' or p['currency']!='CNY' or
                   pd.Timestamp(p['disclosure_date']).date()>=pd.Timestamp(usable).tz_convert('Asia/Shanghai').date()
                   for p in origins):
                raise ValueError('财报来源范围或可用时间不符')
            expected = independent_ratio(factor, period, origins, amounts)
            if not math.isclose(expected, actual, rel_tol=1e-10, abs_tol=1e-10):
                raise ValueError('独立公告重算与发布因子不一致 ' + factor)
            maximum = max(maximum, abs(actual - expected))
            observed.add((period, actual, sources))
        counts[factor] = dict(
            valid_events=len(verified),
            distinct_calculations=len(observed),
            nonannual_calculations=sum(not p.endswith('q4') for p, _, _ in observed),
            by_quarter={q:sum(p.endswith(q) for p,_,_ in observed) for q in ('q1','q2','q3','q4')},
            issuers_by_quarter={q:verified.loc[verified.report_period.str.endswith(q),'security_id'].nunique()
                                for q in ('q1','q2','q3','q4')},
            verified_issuers=verified.security_id.nunique(),
            max_absolute_difference=maximum,
        )
    return counts


def state_before(archive, checks, verified, day):
    state = FinancialState(fields=list(NATIVE))
    prior = checks.loc[pd.to_datetime(checks.disclosure_date).lt(day)]
    for _, current in disclosed_states(
        archive.loc[archive.announced_on.lt(day)], prior, fields=list(NATIVE), proofs=verified
    ):
        state = current
    return state


def check_original_dates(archive, checks, controls):
    verified = proof_lookup(checks)
    quarter_checks = []
    for target in controls:
        day = pd.Timestamp(target['announcement']) + pd.Timedelta(days=1)
        state = state_before(
            archive.loc[archive.stock_code.eq(target['stock_code'])],
            checks.loc[checks.stock_code.eq(target['stock_code'])],
            verified,
            day,
        )
        try:
            amount = state.single_quarter(target['field'], pd.Period(target['quarter'], freq='Q'))
            if abs(amount - target['amount_cny']) > 0.031:
                raise ValueError('独立单季金额与累计差分不符')
            status = 'matched'
        except Missing as exc:
            status = str(exc)
        quarter_checks.append(
            {k: target[k] for k in ('field', 'quarter', 'pdf_page', 'document_sha256')} | {'status': status}
        )
    revisions = []
    matched = checks.loc[checks.admission_class.eq('B')]
    for (code, period, field), group in matched.groupby(['stock_code', 'report_period', 'field']):
        if group.amount_cny.nunique() < 2:
            continue
        unique = group.drop_duplicates(['disclosure_date', 'amount_cny']).sort_values('disclosure_date')
        history = archive.loc[archive.stock_code.eq(code)]
        q = pd.Period(period, freq='Q')
        for earlier, later in zip(unique.to_dict('records'), unique.to_dict('records')[1:]):
            if earlier['amount_cny'] == later['amount_cny']:
                continue
            day = pd.Timestamp(later['disclosure_date'])
            evidence = checks.loc[checks.stock_code.eq(code)]
            before = state_before(history, evidence, verified, day)
            after = state_before(history, evidence, verified, day + pd.Timedelta(days=1))
            if before.periods and max(after.periods)<max(before.periods):
                raise ValueError('旧报告期更正使最新适用报告期倒退')
            old = before.periods.get(q, {}).get(field)
            actual = after.periods.get(q, {}).get(field)
            if not isinstance(actual, tuple) and actual in ('same_day_field_conflict','independent_check_failed','unresolved_correction_notice'):
                revisions.append(dict(code=code,period=period,field=field,changed=later['disclosure_date'],
                                      isolated=actual,latest_report_after=str(max(after.periods)).lower()))
                continue
            if not isinstance(actual, tuple) or abs(actual[0] - later['amount_cny']) > 0.011:
                raise ValueError('实际更正公告后未选用核准版本')
            if isinstance(old, tuple) and old[1]['disclosure_date'] >= later['disclosure_date']:
                raise ValueError('实际更正公告提前泄漏')
            revisions.append(
                dict(
                    code=code,
                    period=period,
                    field=field,
                    original=earlier['disclosure_date'],
                    changed=later['disclosure_date'],
                    previously_known=isinstance(old, tuple),
                    latest_report_after=str(max(after.periods)).lower(),
                )
            )
    return quarter_checks, revisions


def prehistory_coverage(con, scope, parts, day, first):
    """在原候选证券日检查报告期依赖，仅计当时已有的供应商期间，不授予PIT用途。"""
    path = scope.months[day[:7]]
    rows = con.execute(
        """
        SELECT a.security_id, list(DISTINCT r.report_period) FILTER (WHERE r.report_period IS NOT NULL)
        FROM (SELECT security_id FROM read_parquet(?) WHERE trade_date=?) a
        LEFT JOIN read_parquet(?) r ON a.security_id=r.security_id AND r.announced_on < ?
        GROUP BY a.security_id
    """,
        [str(path), day, parts, day],
    ).fetchall()
    counts = {
        k: dict(periods_present=0, missing_periods=0, requires_before_start=0, no_report=0)
        for k in ('ttm', 'ttm_yoy', 'mean_assets')
    }
    first_q = pd.Period(first, freq='Q')

    def flows(q):
        return {q} if q.quarter == 4 else {q, q - 4, q - q.quarter}

    for _, periods in rows:
        if not periods:
            for status in counts.values():
                status['no_report'] += 1
            continue
        known = set(pd.PeriodIndex(periods, freq='Q'))
        q = max(known)
        for key, required in [
            ('ttm', flows(q)),
            ('ttm_yoy', flows(q) | flows(q - 4)),
            ('mean_assets', {q, q - 4}),
        ]:
            reason = (
                'periods_present'
                if required <= known
                else 'requires_before_start' if min(required) < first_q else 'missing_periods'
            )
            counts[key][reason] += 1
    return dict(candidates=len(rows), dependencies=counts)


def verify_financial(settings, mart_path):
    mart, path = read_mart(settings, mart_path)
    if 'field_policy' in mart['dependencies']:
        from .financial_field_acceptance import verify_field_history
        return verify_field_history(settings, mart_path, mart, path)
    core, parts, cells, _ = read_core(
        settings, within_root(settings.warehouse, mart['dependencies']['core']['path'])
    )
    obs = core['dependencies']['evidence']['observations']
    source = json.loads(within_root(settings.warehouse, obs['path']).read_text(encoding='utf-8'))
    scope = HistoricalScope(settings)
    with duckdb.connect() as con:
        events = con.execute('SELECT * FROM read_parquet(?)', [str(path)]).df()
        checks = con.execute('SELECT * FROM read_parquet(?)', [str(cells)]).df()
        verified_ids=sorted(checks.loc[checks.admission_class.eq('B'),'security_id'].unique())
        histories=con.execute('SELECT * FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?))',[parts,verified_ids]).df()
        archive=histories.loc[histories.stock_code.eq('600519.SH')]
        endpoints = [
            con.execute(f'SELECT {fn}(trade_date) FROM read_parquet(?)', [str(scope.months[m])])
            .fetchone()[0]
            .date()
            .isoformat()
            for fn, m in [('min', min(scope.months)), ('max', max(scope.months))]
        ]
        history = {d: prehistory_coverage(con, scope, parts, d, core['first']) for d in endpoints}
    amounts = audit_calculations(events, checks)
    admitted = checks.loc[checks.admission_class.eq('B')].groupby('security_id').disclosure_date.min()
    first_event = events.groupby('security_id').usable_from.min().dt.tz_convert('Asia/Shanghai')
    expected = pd.to_datetime(admitted).dt.tz_localize('Asia/Shanghai') + pd.Timedelta(days=1)
    if set(first_event.index) != set(expected.index) or not first_event.eq(expected).all():
        raise ValueError('未来首次获得原公告证据反向改变了过去的财务事件覆盖')
    sample = checks.loc[checks.stock_code.eq('600519.SH')]
    quarters, revisions = check_original_dates(archive, sample, source['independent_single_quarters'])
    if not revisions:
        raise ValueError('具名样本没有可独立验证的重述金额')
    day = pd.Timestamp('2024-04-03')
    expanded=core.get('edition')=='continuous-field-evidence-v2'
    prefix_history=histories if expanded else archive
    prefix_checks=checks if expanded else sample
    past = event_stream(prefix_history.loc[prefix_history.announced_on.lt(day)],
                        prefix_checks.loc[pd.to_datetime(prefix_checks.disclosure_date).lt(day)])
    full = events.loc[events.security_id.isin(prefix_history.security_id)].sort_values(['security_id','usable_from']).reset_index(drop=True)
    if any(not group.report_period.is_monotonic_increasing for _,group in full.groupby('security_id')):
        raise ValueError('追加旧期披露使最新报告期倒退')
    past_dates = full.usable_from.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).le(day)
    for table in (full, past):
        table['usable_from'] = pd.to_datetime(table.usable_from, utc=True).astype('datetime64[us, UTC]')
        # 离线前缀可能整列为空；Parquet 的浮点 NULL 与构造时的 None 统一类型后逐值精确比较。
        for factor in FACTORS:
            table[factor] = pd.to_numeric(table[factor], errors='raise').astype('float64')
            date_column = factor + '_last_disclosure'
            table[date_column] = pd.to_datetime(table[date_column], errors='raise').astype('datetime64[us]')
    cols=list(full.columns)
    pd.testing.assert_frame_equal(full.loc[past_dates,cols].reset_index(drop=True),past[cols],
                                  check_dtype=False,check_exact=True)
    report = dict(
        kind='financial_acceptance_v1',
        mart=file_reference(settings, mart_path),
        independent_factors=amounts,
        independent_single_quarters=quarters,
        original_restatement_checks=revisions,
        actual_prospective_records=0,
        first_admission_boundary_verified_securities=len(first_event),
        report_period_prehistory=history,
        future_append_unchanged=dict(
            scope='all_admitted_issuers' if expanded else '600519.SH',
            through='2024-04-03 15:01 Asia/Shanghai', events=len(past),issuers=past.security_id.nunique()
        ),
        implementation_sha256=sha256(Path(__file__)),
    )
    if expanded:
        from .financial_page_checks import page_sample
        documents=json.loads(within_root(settings.warehouse,core['dependencies']['evidence']['documents']['path']).read_text(encoding='utf8'))
        report['independent_pdf_engine']=page_sample(settings,documents,events,checks,independent_ratio)
    root = settings.reports / 'financial_acceptance_v1' / mart_path.parent.name
    root.mkdir(parents=True, exist_ok=True)
    from .infra.hashing import fingerprint
    version=fingerprint([report['implementation_sha256'],report['independent_pdf_engine'].get('implementation'),
                         report['independent_pdf_engine'].get('engine')]) if expanded else report['implementation_sha256']
    dest = root / (version + '.json')
    with exclusive_file_lock(root / 'verify.lock'):
        if dest.exists():
            if json.loads(dest.read_text(encoding='utf-8')) != report:
                raise ValueError('验收复算结果与原发布不一致')
        else:
            json_new(dest, report)
    return dest
