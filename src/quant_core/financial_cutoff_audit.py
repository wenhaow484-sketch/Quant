"""在独立目录重放披露日边界。此模块不参与财务生产准入。"""

from collections import Counter, defaultdict
import csv
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd

from .config import PROJECT_ROOT, within_root
from .financial_fields import KEYS, NATIVE
from .financial_warehouse import read_core
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_data import ReferenceProvider, collect
from .reference_quality import read_raw
from .replay_inputs import FrozenReader


CONFIG = PROJECT_ROOT / 'config/financial_cutoff_audit_v1.json'
METHOD = 'get_fina_reports'
SCREEN = '688795.SH'
SCREEN_DAY = '2025-11-14'
SCREEN_FIELDS = [
    'symbol',
    'date',
    'quarter',
    'bs_acct_payable',
    'is_adj_credit_impair',
    'cfs_cash_inflow_operating',
    'cfs_cash_oth_operating',
]
PASS, FAIL, UNKNOWN = '通过', '失败', '证据不足'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def isolated(settings, run):
    if not re.fullmatch(r'[0-9]{8}(?:-[a-z0-9]{1,16})?', run):
        raise ValueError('审计批次名须为八位日期及可选短后缀')
    root = within_root(settings.reports, 'financial_date_audit_v1/' + run)
    return replace(
        settings,
        warehouse=root,
        **{k: within_root(root, k) for k in ('raw', 'state', 'reports', 'core', 'mart')},
        catalog=within_root(root, 'catalog.duckdb'),
    )


def boundaries(day):
    event = date.fromisoformat(day)
    return [(event + timedelta(days=n)).isoformat() for n in (-1, 0, 1, 7)]


def request_plan(cfg):
    groups = defaultdict(list)
    for c in cfg['cases']:
        groups[c['symbol'], c['quarter']].append(c)
    tasks = []

    def add(symbol, first, last, fields, days, projection):
        for day in [*sorted(set(days)), None]:
            for latest in (False, True):
                params = dict(
                    symbol=symbol,
                    start_quarter=first,
                    end_quarter=last,
                    fields=list(fields),
                    is_latest=latest,
                )
                if day:
                    params['date'] = day.replace('-', '')
                name = f"{symbol}-{first}-{projection}-{day or 'omitted'}-{int(latest)}"
                tasks.append(dict(id=name, method=METHOD, params=params))

    for (symbol, quarter), cases in groups.items():
        dates = {day for c in cases for e in c['events'] for day in boundaries(e['day'])}
        fields = KEYS + sorted({NATIVE[c['field']] for c in cases})
        add(symbol, quarter, quarter, fields, dates | {cfg['later']}, 'filing')
    screen_days = [*boundaries(SCREEN_DAY), cfg['later']]
    add(SCREEN, '2024q1', '2026q1', SCREEN_FIELDS, screen_days, 'example')
    add(SCREEN, '2024q1', '2026q1', SCREEN_FIELDS + ['if_adjusted'], screen_days, 'flag')
    add(SCREEN, '2024q1', '2026q1', [], [SCREEN_DAY], 'full')
    return tasks


def filing_evidence(settings, cfg):
    """由冻结原公告单元格取数；不以供方匹配结果或既有 B/C 标记选例。"""
    reader = FrozenReader(settings)
    release = read(within_root(PROJECT_ROOT, cfg['source_release']))
    deps = reader.json(release['core'])['dependencies']['evidence']
    cells = reader.json(deps['observations'])['observations']
    documents = reader.json(deps['documents'])['files']
    docs = {(d['sha256'], d['url']): d for d in documents}
    facts = defaultdict(list)
    for cell in cells:
        key = (
            cell['stock_code'],
            cell['report_period'],
            cell['field'],
            cell['disclosure_date'],
            cell['document_sha256'],
        )
        facts[key].append(cell)
    cases = []
    for c in cfg['cases']:
        events = []
        for e in c['events']:
            key = (c['symbol'], c['quarter'], c['field'], e['day'], e['pdf_sha256'])
            matches = facts.get(key, [])
            if len(matches) != 1:
                raise ValueError('原公告单元格不唯一或缺失')
            cell = matches[0]
            doc = docs[cell['document_sha256'], cell['source_url']]
            column = 'comparative' if e['event'].endswith('comparative') else 'current'
            basis = 'instant' if c['field'] == 'total_assets' else 'ytd'
            if (
                doc['symbol'] != c['symbol']
                or doc['announced_on'] != e['day']
                or cell['scope'] != 'consolidated'
                or cell['currency'] != 'CNY'
                or cell['period_basis'] != basis
                or cell['column'] != column
                or cell['original_unit'] not in ('元', '百万元')
                or not cell['pdf_page'] > 0
            ):
                raise ValueError('原件发行人、日期、列、口径或单位不符')
            reader.file(dict(path=doc['file'], sha256=doc['sha256']))
            if e['event'] == 'corrected_report' and doc['kind'] != 'corrected_report':
                raise ValueError('缺少具名修订全文')
            if events:
                same = Decimal(str(cell['amount_cny'])) == Decimal(str(events[-1]['amount_cny']))
                if e['day'] <= events[-1]['day'] or same != (e['event'] == 'unchanged_comparative'):
                    raise ValueError('原件顺序或金额变化与预登记事件矛盾')
            elif e['event'] != 'first':
                raise ValueError('缺少期间原始报告')
            events.append(
                cell | e | dict(pdf_file=doc['file'], title=doc['title'], filing_period=doc['quarter'])
            )
        cases.append(c | dict(events=events))
    return cases, release['core']


def collect_raw(settings, run):
    cfg = read(CONFIG)
    audit = isolated(settings, run)
    tasks = request_plan(cfg)
    _, source = filing_evidence(settings, cfg)
    receipt = audit.warehouse / 'raw-receipt.json'
    with exclusive_file_lock(audit.warehouse / 'audit.lock'):
        if receipt.exists():
            raise FileExistsError('本批次已经封存；使用 replay，独立观察请另取批次名')
        # 仅 Raw 目录及其目录库隔离。正式网关、认证和全项目额度计数仍由原 settings 控制。
        path = collect(audit, tasks, provider=ReferenceProvider(settings, tasks))
        results = read(path)['results']
        if any(r['status'] not in ('OK', 'EMPTY') for r in results):
            raise RuntimeError('请求未全部完成，错误保留在独立收据；同批次可续采')
        json_new(
            receipt, dict(config_sha256=sha256(CONFIG), core=source, collection=file_reference(audit, path))
        )
    return receipt


def rows_of(frame):
    # 仅作对照。原 SDK 标量类型、空值、索引及重复次数均保存在独立 Raw。
    return frame.astype(object).where(pd.notna(frame), None).to_dict('records')


def record_day(row):
    try:
        return date.fromisoformat(str(row.get('date'))).isoformat()
    except ValueError:
        return None


def amount_equal(left, right):
    return left is not None and right is not None and Decimal(str(left)) == Decimal(str(right))


def bag(rows, columns):
    return Counter(tuple(r.get(k) for k in columns) for r in rows)


def latest_check(all_rows, latest_rows):
    """比较每个证券报告期的最大返回日期及整行；同日不同内容无可证明的先后。"""

    def groups(rows):
        out = defaultdict(list)
        for row in rows:
            out[row.get('symbol'), row.get('quarter')].append(row)
        return out

    all_groups, latest = groups(all_rows), groups(latest_rows)
    if set(all_groups) != set(latest):
        return FAIL, 'different_periods'
    if not all_groups:
        return UNKNOWN, 'both_empty'
    if any(record_day(r) is None for r in all_rows + latest_rows):
        return UNKNOWN, 'missing_return_date'
    ambiguous = False
    for key, group in all_groups.items():
        last = max(record_day(r) for r in group)
        candidates = [r for r in group if record_day(r) == last]
        if len(latest[key]) != 1 or latest[key][0] not in candidates:
            return FAIL, 'latest_not_one_max_date_row'
        ambiguous |= any(r != candidates[0] for r in candidates)
    if ambiguous:
        return UNKNOWN, 'max_date_matched_but_tie_unordered'
    return PASS, 'one_matching_max_date_row_per_period'


def asof_value(events, field, cutoff, rows):
    """即使返回 date 被标在旧日，也检验旧截止下的金额是否已被未来更正污染。"""
    known = [e for e in events if e['day'] <= cutoff]
    future_changes = [
        e for e in events if e['day'] > cutoff and e['event'] in ('corrected_report', 'restated_comparative')
    ]
    values = [r[field] for r in rows if r.get(field) is not None]
    for value in values:
        if any(amount_equal(value, e['amount_cny']) for e in future_changes) and not any(
            amount_equal(value, e['amount_cny']) for e in known
        ):
            return FAIL, 'critical_future_revision_value'
    if any(record_day(r) and record_day(r) > cutoff for r in rows):
        return FAIL, 'returned_date_after_cutoff'
    if any(record_day(r) is None or field not in r for r in rows):
        return UNKNOWN, 'missing_date_or_field'
    if not known:
        if not rows:
            return PASS, 'empty_before_first_filing'
        # 首份定期全文不排除更早的其他法定披露；有非空数时需追查独立来源。
        return UNKNOWN, 'pre_filing_value_needs_earlier_source' if values else 'pre_filing_null'
    if any(amount_equal(v, known[-1]['amount_cny']) for v in values):
        return PASS, 'known_amount_returned'
    if not rows or not values:
        return UNKNOWN, 'no_rows_after_filing' if not rows else 'field_null_after_filing'
    if all(any(amount_equal(v, e['amount_cny']) for e in known[:-1]) for v in values):
        return FAIL, 'only_superseded_amount_returned'
    return UNKNOWN, 'unattributed_amount'


def read_responses(settings, tasks, receipt):
    reader = FrozenReader(settings)
    collection = reader.json(receipt['collection'])
    plan = reader.file(
        dict(
            path=str(Path(receipt['collection']['path']).with_name('request_plan.json')),
            sha256=collection['plan_sha256'],
        )
    )
    if read(plan)['tasks'] != tasks or [r['task'] for r in collection['results']] != tasks:
        raise ValueError('请求清单与独立收据不符')
    responses = {}
    for item in collection['results']:
        task, rec = item['task'], item['record']
        frame, meta = read_raw(reader, rec)
        p = task['params']
        if (
            meta['method'] != METHOD
            or meta['params'] != p
            or item['rows'] != len(frame)
            or item['fetched_at'] != meta['fetched_at']
            or meta['fetched_at'] != rec['fetched_at']
        ):
            raise ValueError('请求与 Raw 绑定不符')
        rows = rows_of(frame)
        responses[task['id']] = dict(
            id=task['id'],
            params=p,
            rows=rows,
            columns=list(frame.columns),
            fetched_at=meta['fetched_at'],
            raw=rec['manifest_path'],
            raw_sha256=rec['manifest_sha256'],
        )
    return responses, collection


def request_results(responses):
    requests = []
    for ident, res in responses.items():
        p, rows = res['params'], res['rows']
        cutoff = date.fromisoformat(p['date']).isoformat() if 'date' in p else None
        days = [record_day(r) for r in rows]
        keys = [(r.get('symbol'), r.get('quarter'), day) for r, day in zip(rows, days)]
        projection = p['fields'] or res['columns']
        schema_ok = not rows or not set(projection).difference(res['columns'])
        scope_ok = all(
            code == p['symbol'] and q is not None and p['start_quarter'] <= q <= p['end_quarter']
            for code, q, _ in keys
        )
        status, note = latest_check(responses[ident[:-1] + '0']['rows'], responses[ident[:-1] + '1']['rows'])
        group_id = ident.removesuffix(f"-{cutoff or 'omitted'}-{int(p['is_latest'])}")
        unrestricted = responses[group_id + '-omitted-0']['rows']
        prefix = [r for r in unrestricted if record_day(r) and cutoff and record_day(r) <= cutoff]
        prefix_equal = (
            bag(rows, projection) == bag(prefix, projection) if cutoff and not p['is_latest'] else None
        )
        requests.append(
            dict(
                request_id=ident,
                method=METHOD,
                symbol=p['symbol'],
                first=p['start_quarter'],
                last=p['end_quarter'],
                cutoff=cutoff,
                is_latest=p['is_latest'],
                requested_fields=json.dumps(p['fields']),
                fetched_at=res['fetched_at'],
                raw=res['raw'],
                raw_sha256=res['raw_sha256'],
                rows=len(rows),
                columns=len(res['columns']),
                schema_ok=schema_ok,
                scope_ok=scope_ok,
                missing_return_dates=days.count(None),
                rows_after_cutoff=sum(bool(d and cutoff and d > cutoff) for d in days),
                rows_earlier_than_cutoff=sum(bool(d and cutoff and d < cutoff) for d in days),
                duplicate_extra_rows=len(rows) - len(bag(rows, res['columns'])),
                same_period_day_extra_rows=len(keys) - len(set(keys)),
                latest_check=status,
                latest_reason=note,
                false_equals_date_filtered_omitted=prefix_equal,
            )
        )
    return requests


def compare_filings(cases, responses, later):
    evidence, checks = [], []
    for case in cases:
        symbol, q, field = case['symbol'], case['quarter'], NATIVE[case['field']]
        events = case['events']

        def response(day, latest):
            return responses[f"{symbol}-{q}-filing-{day or 'omitted'}-{int(latest)}"]

        for idx, event in enumerate(events):
            day, kind, amount = event['day'], event['event'], event['amount_cny']
            base = dict(
                symbol=symbol,
                quarter=q,
                field=field,
                event=kind,
                filing_day=day,
                filing_period=event['filing_period'],
                filed_amount_cny=amount,
                column=event['column'],
                original_unit=event['original_unit'],
                currency=event['currency'],
                scope=event['scope'],
                period_basis=event['period_basis'],
                title=event['title'],
                pdf=event['source_url'],
                pdf_sha256=event['pdf_sha256'],
                pdf_page=event['pdf_page'],
            )
            if idx:
                previous = events[idx - 1]
                base.update(
                    previous_filing_day=previous['day'],
                    previous_paper=previous['source_url'],
                    previous_page=previous['pdf_page'],
                    previous_amount_cny=previous['amount_cny'],
                )
            dates = [*boundaries(day), later, None]
            for cutoff, boundary in zip(dates, ['D-1', 'D', 'D+1', 'D+7', 'later', 'omitted'], strict=True):
                for latest in (False, True):
                    res = response(cutoff, latest)
                    asof = cutoff or str(pd.Timestamp(res['fetched_at']).tz_convert('Asia/Shanghai').date())
                    rows = res['rows']
                    status, reason = asof_value(events, field, asof, rows)
                    if any(r.get('symbol') != symbol or r.get('quarter') != q for r in rows):
                        status, reason = FAIL, 'different_issuer_or_period'
                    known = [e for e in events if e['day'] <= asof]
                    for ordinal, row in enumerate(rows or [{}]):
                        v, d = row.get(field), record_day(row)
                        papers = [e for e in events if e['day'] == d and amount_equal(v, e['amount_cny'])]
                        row_status, row_reason = UNKNOWN, 'no_matching_dated_original'
                        if not rows:
                            row_status, row_reason = status, reason
                        elif status == FAIL and reason == 'different_issuer_or_period':
                            row_status, row_reason = FAIL, reason
                        elif d:
                            # 截止正确而日期被回标也需要单独发现；同值只证明金额，不能认证其他日期的文件。
                            verdict, issue = asof_value(events, field, min(d, asof), [row])
                            if verdict == FAIL and issue != 'only_superseded_amount_returned':
                                row_status, row_reason = verdict, issue
                            elif papers:
                                row_status, row_reason = PASS, 'matched_dated_paper_cell'
                            elif v is None:
                                row_reason = 'null_field'
                        evidence.append(
                            base
                            | dict(
                                boundary=boundary,
                                cutoff=cutoff,
                                is_latest=latest,
                                request_id=res['id'],
                                fetched_at=res['fetched_at'],
                                raw=res['raw'],
                                ordinal=ordinal if rows else None,
                                returned_day=d,
                                returned_value=v,
                                cell_state='no_row' if not rows else 'null' if v is None else 'value',
                                if_adjusted=row.get('if_adjusted'),
                                exact_paper_page=papers[0]['pdf_page'] if papers else None,
                                exact_paper=papers[0]['source_url'] if papers else None,
                                asof_expected_cny=known[-1]['amount_cny'] if known else None,
                                asof_verdict=status,
                                asof_reason=reason,
                                verdict=row_status,
                                reason=row_reason,
                            )
                        )

            def check(test, status, reason, *requests):
                if any(
                    r.get('symbol') != symbol or r.get('quarter') != q
                    for req in requests
                    for r in req['rows']
                ):
                    status, reason = FAIL, 'different_issuer_or_period'
                checks.append(
                    base
                    | dict(
                        test=test,
                        verdict=status,
                        reason=reason,
                        request_ids='|'.join(r['id'] for r in requests),
                    )
                )

            for latest in (False, True):
                pre, on, next_day, week = [response(t, latest) for t in dates[:4]]
                pre_status, pre_reason = asof_value(events, field, dates[0], pre['rows'])
                on_status, on_reason = asof_value(events, field, day, on['rows'])
                window = (on, next_day, week, response(later, latest))
                visible = next(
                    (r for r in window if any(amount_equal(x.get(field), amount) for x in r['rows'])), None
                )
                delay = (
                    (date.fromisoformat(visible['params']['date']) - date.fromisoformat(day)).days
                    if visible
                    else None
                )
                visibility = f'first_matching_sample_D+{delay}' if visible else 'not_seen_in_sampled_windows'
                if kind == 'first':
                    check('A_before_first', pre_status, pre_reason, pre)
                    check('B_first_amount', PASS if visible else UNKNOWN, visibility, *window)
                elif kind in ('corrected_report', 'restated_comparative'):
                    check('C_before_revision', pre_status, pre_reason, pre)
                    check('D_new_value_on_revision_day', on_status, on_reason, on)
                    check('D_revised_amount_first_sample', PASS if visible else UNKNOWN, visibility, *window)
            original = events[idx - 1]['amount_cny'] if idx else None
            all_on, last = response(day, False), response(later, False)
            if kind in ('corrected_report', 'restated_comparative'):
                for result in (all_on, last):
                    old_records = [
                        r
                        for r in response(dates[0], False)['rows']
                        if record_day(r) == events[idx - 1]['day'] and amount_equal(r.get(field), original)
                    ]
                    columns = KEYS + sorted(set(response(dates[0], False)['params']['fields']) - set(KEYS))
                    retained = bool(old_records) and bag(old_records, columns) <= bag(result['rows'], columns)
                    check(
                        'D_previous_version_in_false',
                        PASS if retained else FAIL,
                        'old_dated_value_retained' if retained else 'previous_version_missing',
                        result,
                    )
            dated = [r for r in all_on['rows'] if record_day(r) == day and amount_equal(r.get(field), amount)]
            if kind.endswith('comparative'):
                check(
                    'F_comparison_has_own_dated_amount',
                    PASS if dated else FAIL,
                    'dated_comparative_found' if dated else 'no_matching_comparative_row',
                    all_on,
                    last,
                )
            following = response(dates[2], False)
            stable = any(r in following['rows'] for r in dated)
            check(
                'G_paper_day_stable_on_next_query',
                PASS if stable else UNKNOWN,
                'dated_row_matches_filing_and_persists' if stable else 'no_independent_dated_match',
                all_on,
                following,
            )
    return evidence, checks


def compare_example(responses, source):
    path = source.warehouse / 'ipo-cells.json'
    cells = {}
    doc = {}
    if path.exists():
        proof = read(path)
        doc = proof['document']
        if (
            doc['symbol'] != SCREEN
            or doc['day'] != SCREEN_DAY
            or sha256(within_root(source.warehouse, doc['file'])) != doc['sha256']
        ):
            raise ValueError('招股附录原件或披露日期不符')
        cells = {(c['quarter'], c['native_field']): c for c in proof['cells']}
        if len(cells) != len(proof['cells']):
            raise ValueError('手读原页位置重复')
    evidence = []
    for res in responses.values():
        p = res['params']
        if p['symbol'] != SCREEN:
            continue
        cutoff = date.fromisoformat(p['date']).isoformat() if 'date' in p else None
        for ordinal, row in enumerate(res['rows'] or [{}]):
            q, day = row.get('quarter'), record_day(row)
            for field in SCREEN_FIELDS[3:]:
                cell = cells.get((q, field), {}) if day == SCREEN_DAY and row.get('symbol') == SCREEN else {}
                value = row.get(field)
                status, reason = UNKNOWN, 'unmatched_original_page'
                if cell and value is not None:
                    match = amount_equal(value, cell['amount_cny'])
                    status, reason = (
                        (PASS, 'same_day_original_cell') if match else (FAIL, 'paper_value_differs')
                    )
                elif value is None:
                    reason = 'no_row' if not row else 'null_field'
                evidence.append(
                    dict(
                        symbol=SCREEN,
                        quarter=q,
                        field=field,
                        event='IPO_publication',
                        filing_day=SCREEN_DAY,
                        cutoff=cutoff,
                        is_latest=p['is_latest'],
                        request_id=res['id'],
                        raw=res['raw'],
                        fetched_at=res['fetched_at'],
                        ordinal=ordinal if row else None,
                        returned_day=day,
                        returned_value=value,
                        if_adjusted=row.get('if_adjusted'),
                        flag_requested=not p['fields'] or 'if_adjusted' in p['fields'],
                        cell_state='no_row' if not row else 'null' if value is None else 'value',
                        title=doc.get('title'),
                        pdf=doc.get('url'),
                        pdf_sha256=doc.get('sha256'),
                        pdf_page=cell.get('pdf_page'),
                        column=cell.get('column'),
                        period_basis=cell.get('period_basis'),
                        original_unit=cell.get('unit'),
                        currency=cell.get('currency'),
                        scope=cell.get('scope'),
                        filed_amount_cny=cell.get('amount_cny'),
                        verdict=status,
                        reason=reason,
                    )
                )
    return evidence, sha256(path) if path.exists() else None


def example_checks(responses):
    def result(projection, cutoff, latest=False):
        return responses[f'{SCREEN}-2024q1-{projection}-{cutoff}-{int(latest)}']

    checks = []

    def add(test, matched, reason, *requests):
        checks.append(
            dict(
                symbol=SCREEN,
                event='IPO_publication',
                filing_day=SCREEN_DAY,
                test=test,
                verdict=PASS if matched else FAIL,
                reason=reason,
                request_ids='|'.join(r['id'] for r in requests),
            )
        )

    for day in [SCREEN_DAY, 'omitted']:
        for latest in (False, True):
            narrow, flag, full = [result(k, day, latest) for k in ('example', 'flag', 'full')]
            for r in (narrow, flag):
                columns = r['params']['fields']
                same = bag(r['rows'], columns) == bag(full['rows'], columns)
                add(
                    'F_projection_multiplicity',
                    same,
                    'full_and_projected_multisets_' + ('equal' if same else 'differ'),
                    r,
                    full,
                )
    before, on, after = [result('example', d) for d in boundaries(SCREEN_DAY)[:3]]
    earlier = [r for r in on['rows'] if record_day(r) and record_day(r) < SCREEN_DAY]
    stable = (
        bool(earlier)
        and bag(earlier, SCREEN_FIELDS) == bag(before['rows'], SCREEN_FIELDS)
        and bag(on['rows'], SCREEN_FIELDS) <= bag(after['rows'], SCREEN_FIELDS)
    )
    add(
        'G_earlier_dates_persist_across_cutoffs',
        stable,
        'original_return_dates_persist' if stable else 'cutoff_history_differs',
        before,
        on,
        after,
    )
    return checks


def documented_example(responses):
    """按展示列及出现次数比较固定文档示例，区分同一张表的重复与不同报告期同日披露。"""
    ref = PROJECT_ROOT.parent / (PROJECT_ROOT.name + '.local') / 'vendor_docs/pandadata'
    path = ref / 'api-docs.md'
    expected = '3b523b87d0b0bbc0f4494d17afc7dee1b5a67051e204a7594f3a4f5b23bcb34a'
    if not path.is_file() or sha256(path) != expected:
        return dict(verdict=UNKNOWN, reason='pinned_local_document_unavailable')
    section = path.read_text(encoding='utf-8').split('**2. get_fina_reports - ', 1)[1]
    example = section.split('**响应示例**', 1)[1].split('```text', 1)[1].split('```', 1)[0]
    header, *lines = example.strip().splitlines()
    columns = header.split()
    if columns != ['symbol', 'quarter', 'date', *SCREEN_FIELDS[3:]]:
        raise ValueError('本地示例列错位')
    original = []
    for ordinal, line in enumerate(lines):
        index, code, q, day, *amounts = line.split()
        if int(index) != ordinal or code != SCREEN or len(amounts) != len(columns) - 3:
            raise ValueError('本地示例行无法完整定位')
        original.append((code, q, day, *(None if v == 'None' else Decimal(v) for v in amounts)))
    res = responses[f'{SCREEN}-2024q1-example-{SCREEN_DAY}-0']
    current = [
        (
            r['symbol'],
            r['quarter'],
            r['date'],
            *(None if r[c] is None else Decimal(str(r[c])) for c in columns[3:]),
        )
        for r in res['rows']
    ]
    return dict(
        source_sha256=expected,
        request_id=res['id'],
        documented_rows=len(original),
        documented_distinct=len(set(original)),
        current_rows=len(current),
        current_distinct=len(set(current)),
        same_distinct_values=set(original) == set(current),
        same_multiplicity=Counter(original) == Counter(current),
        reason_for_documented_repetitions=UNKNOWN,
    )


def archive_checks(settings, cfg, responses):
    """冻结 Raw 与 Core 只用作同源复核，不代替独立原公告。"""
    reader = FrozenReader(settings)
    release = read(within_root(PROJECT_ROOT, cfg['source_release']))
    _, parts, _, _ = read_core(settings, reader.file(release['core']))
    fields = ['net_profit', 'operating_cashflow', 'total_assets']
    results = []
    with duckdb.connect(config={'threads': 2}) as con:
        for c in cfg['cases']:
            symbol, q, f = c['symbol'], c['quarter'], c['field']
            frame = con.execute(
                """SELECT stock_code AS symbol, report_period AS quarter,
                strftime(CAST(announced_on AS DATE), '%Y%m%d') AS date, if_adjusted,
                net_profit, operating_cashflow, total_assets FROM read_parquet(?)
                WHERE stock_code=? AND report_period=?""",
                [parts, symbol, q],
            ).df()
            old = rows_of(frame.rename(columns={k: NATIVE[k] for k in fields}))
            new = responses[f"{symbol}-{q}-filing-{cfg['later']}-0"]
            results.append(
                dict(
                    symbol=symbol,
                    quarter=q,
                    field=NATIVE[f],
                    test='frozen_core_same_cutoff',
                    matched=bag(old, KEYS + [NATIVE[f]]) == bag(new['rows'], KEYS + [NATIVE[f]]),
                    frozen_rows=len(old),
                    request_id=new['id'],
                    source=release['core'],
                )
            )

    v1 = read(within_root(PROJECT_ROOT, release['baseline_release']))
    prior = reader.json(reader.json(v1['version_checks'])['collection'])
    item = next(i for i in prior['results'] if i['task']['id'] == 'old_document_case')
    frame, meta = read_raw(reader, item['record'])
    res = responses[f'{SCREEN}-2024q1-flag-{SCREEN_DAY}-0']
    p = meta['params']
    if (
        p['symbol'] != [SCREEN]
        or p['date'] != SCREEN_DAY
        or p['is_latest'] is not False
        or (p['start_quarter'], p['end_quarter']) != ('2024q1', '2026q1')
        or set(p['fields']) != set(res['params']['fields'])
    ):
        raise ValueError('旧 Raw 的比较条件不符')
    results.append(
        dict(
            symbol=SCREEN,
            test='previous_raw_same_projection',
            matched=bag(rows_of(frame), p['fields']) == bag(res['rows'], p['fields']),
            frozen_rows=len(frame),
            request_id=res['id'],
            source=dict(path=item['record']['manifest_path'], sha256=item['record']['manifest_sha256']),
        )
    )
    reader.confirm_unchanged()
    return results


def csv_bytes(rows):
    columns = list(dict.fromkeys(k for r in rows for k in r))
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode('utf-8-sig')


def replay(settings, run, ipo_run=None):
    audit = isolated(settings, run)
    receipt = read(audit.warehouse / 'raw-receipt.json')
    cfg = read(CONFIG)
    cases, core = filing_evidence(settings, cfg)
    if receipt['config_sha256'] != sha256(CONFIG) or receipt['core'] != core:
        raise ValueError('审计输入与封存版本不符')
    responses, collection = read_responses(audit, request_plan(cfg), receipt)
    requests = request_results(responses)
    evidence, checks = compare_filings(cases, responses, cfg['later'])
    screenshot, ipo_sha = compare_example(responses, isolated(settings, ipo_run or run))
    checks.extend(example_checks(responses))
    archive = archive_checks(settings, cfg, responses)
    for case in cases:
        # 用实际不传 date 的请求作对照；只有当新旧数额确实不同时才有辨识力。
        symbol, q, f = case['symbol'], case['quarter'], NATIVE[case['field']]
        undated = responses[f'{symbol}-{q}-filing-omitted-1']
        for e in case['events']:
            if e['event'] not in ('corrected_report', 'restated_comparative'):
                continue
            day = boundaries(e['day'])[0]
            pre = responses[f'{symbol}-{q}-filing-{day}-1']
            result, reason = asof_value(case['events'], f, day, pre['rows'])
            current = any(amount_equal(r.get(f), e['amount_cny']) for r in undated['rows'])
            if current and result == PASS:
                reason = 'old_value_before_revision_differs_from_undated_latest'
            elif result != FAIL:
                result, reason = UNKNOWN, 'undated_control_not_discriminating'
            checks.append(
                dict(
                    symbol=symbol,
                    quarter=q,
                    field=f,
                    event=e['event'],
                    filing_day=e['day'],
                    pdf=e['source_url'],
                    pdf_page=e['pdf_page'],
                    test='E_cutoff_latest_vs_undated',
                    verdict=result,
                    reason=reason,
                    request_ids=pre['id'] + '|' + undated['id'],
                )
            )
    files = {
        'evidence.csv': csv_bytes(evidence + screenshot),
        'requests.csv': csv_bytes(requests),
        'checks.csv': csv_bytes(checks),
    }
    transfers = collection['network_transfers']
    summary = dict(
        kind='financial_cutoff_audit_v1',
        research_admission_changed=False,
        raw_receipt=receipt,
        implementation_sha256=sha256(Path(__file__)),
        ipo_evidence_sha256=ipo_sha,
        archive_checks=archive,
        documented_example=documented_example(responses),
        cases=len(cases),
        filing_field_events=sum(len(c['events']) for c in cases),
        requests=len(requests),
        responses_rows=sum(r['rows'] for r in requests),
        transfers=dict(Counter(t['kind'] for t in transfers)),
        request_body_bytes=sum(t['request_body_bytes'] for t in transfers),
        response_body_bytes=sum(t['response_body_bytes'] for t in transfers),
        verdicts={
            test: dict(Counter(c['verdict'] for c in checks if c['test'] == test))
            for test in sorted({c['test'] for c in checks})
        },
        files={name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
    )
    body = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    files['summary.json'] = body
    dest = audit.warehouse / ('result-' + hashlib.sha256(body).hexdigest()[:16])
    with exclusive_file_lock(audit.warehouse / 'audit.lock'):
        if dest.exists():
            if any((dest / k).read_bytes() != v for k, v in files.items()):
                raise ValueError('已封存分析文件与重新计算结果不同')
        else:
            with TemporaryDirectory(dir=audit.warehouse) as temp:
                stage = Path(temp) / 'result'
                stage.mkdir()
                for k, v in files.items():
                    (stage / k).write_bytes(v)
                stage.rename(dest)
    return dest / 'summary.json'
