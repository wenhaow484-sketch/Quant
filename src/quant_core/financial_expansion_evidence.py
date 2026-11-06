"""绑定已归档的发行人原件，保存逐文件解析、失败及修订隔离证据。"""

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
import re
import time

from . import financial_disclosure
from .bulk_month import fingerprint
from .config import within_root
from .financial_filing_campaign import campaign, read_json
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


def parser_identity(fields):
    import fitz

    sources = dict(
        parser=sha256(financial_disclosure.__file__), extraction=sha256(__file__), pymupdf=fitz.VersionBind
    )
    return sources, fingerprint(dict(sources=sources, fields=fields))


def document_key(item):
    return fingerprint([item[k] for k in ('symbol', 'url', 'announced_on', 'quarter', 'kind', 'sha256')])


def warm_campaign(settings, config_path):
    """采集并行时先解析已完成的证券；此步骤没有发布权限。"""
    plan, root, _ = campaign(settings, config_path)
    fields = plan['config']['core_fields']
    _, version = parser_identity(fields)
    cache = settings.reports / 'financial_pdf_parses_v2' / version
    cache.mkdir(parents=True, exist_ok=True)
    visited = set()
    with exclusive_file_lock(root / 'parser_warm.lock'), ProcessPoolExecutor(max_workers=5) as pool:
        while True:
            inventories = sorted(p for p in root.glob('*/documents-*.json') if p not in visited)
            jobs = []
            for p in inventories:
                for item in read_json(p)['documents']:
                    if item['status'] == 'ready':
                        dest = cache / (document_key(item) + '.json')
                        if not dest.exists():
                            jobs.append((within_root(settings.warehouse, item['file']), item, fields, dest))
                visited.add(p)
            for _ in pool.map(parse_document, {j[-1]: j for j in jobs}.values(), chunksize=2):
                pass
            done = list(root.glob('inventory-*.json'))
            if done and not inventories:
                return cache
            if not jobs:
                time.sleep(6)


def parse_document(job):
    import fitz

    pdf, item, fields, output = job
    if sha256(pdf) != item['sha256']:
        raise ValueError('原件哈希不符')
    if output.is_file():
        return read_json(output) | dict(item=item)
    diag = {}
    facts = []
    try:
        with fitz.open(pdf) as doc:
            if item['kind'] in ('report', 'corrected_report'):
                facts = financial_disclosure.read_statements(doc, item, core_fields=fields, diagnostics=diag)
            else:
                # 更正说明须另行逐项定位。记录明示的历史会计期间，不能用公告日期代替。
                text = financial_disclosure.compact(''.join(page.get_text() for page in doc))
                diag['financial_notice'] = (
                    bool(
                        re.search(
                            '合并财务报表|会计差错更正|更正后的?财务报表|追溯重述|'
                            '合并资产负债表|合并利润表|合并现金流量表',
                            text,
                        )
                    )
                    or not text
                )
                diag['notice_years'] = sorted(
                    {y for y in re.findall(r'(20\d{2})年', text) if '2018' <= y <= item['announced_on'][:4]}
                )
    except (ValueError, IndexError, RuntimeError) as exc:
        facts = []
        diag['failure'] = 'pdf_parse_' + type(exc).__name__
    result = dict(item=item, diagnostics=diag, observations=facts)
    try:
        json_new(output, result)
    except FileExistsError:
        other = read_json(output)
        if other['diagnostics'] != diag or other['observations'] != facts:
            raise ValueError('并发解析同一原件所得证据不一致') from None
    return result


def resolve_documents(parsed, previous, fields):
    """同一证券的依据只能来自更早的、明确采用人民币/企业会计准则的年度原件。"""
    observations, guards, outcomes = [], [], []
    basis = {}
    # 先读历史编制基础，再处理同日公告，不靠同日文件名取得先后关系。
    by_day = defaultdict(list)
    for result in parsed:
        i = result['item']
        by_day[i['announced_on']].append(result)
    for day, batch in sorted(by_day.items()):
        for r in batch:
            item = r['item']
            doc = item['sha256']
            meta = r['diagnostics']
            symbol = item['symbol']
            prior = basis.get(symbol)
            accepted = []
            for cell in r['observations']:
                cell = cell.copy()
                support = (
                    prior
                    and meta['domestic_quarter_template']
                    and not meta['alternative_basis']
                    and (date.fromisoformat(day) - date.fromisoformat(prior['day'])).days <= 455
                )
                if cell['currency_confirmation'] == 'needs_prior_cny' and not support:
                    continue
                if support and (
                    cell['currency_confirmation'] == 'needs_prior_cny'
                    or cell['accounting_standard'] == 'unspecified'
                ):
                    if cell['accounting_standard'] == 'unspecified':
                        cell.update(
                            accounting_standard='PRC_CAS',
                            basis_confirmation='identified_domestic_quarter_and_prior_annual',
                        )
                    cell.update(prior_basis_document=prior['sha256'], prior_basis_disclosure=prior['day'])
                accepted.append(cell)
            observations.extend(accepted)
            outcomes.append(
                dict(
                    symbol=symbol,
                    quarter=item['quarter'],
                    day=day,
                    kind=item['kind'],
                    sha256=doc,
                    accepted=len(accepted),
                    diagnostics=meta,
                    missing_current=sorted(
                        set(fields) - {x['field'] for x in accepted if x['column'] == 'current'}
                    ),
                )
            )
        for r in batch:
            i, m = r['item'], r['diagnostics']
            if i['kind'] == 'corrected_report' or (
                i['kind'] in ('correction_notice', 'unassigned_correction')
                and (m.get('financial_notice') or m.get('failure'))
            ):
                guards.append(
                    dict(
                        symbol=i['symbol'],
                        day=day,
                        periods=[i['quarter']] if i['quarter'] else [],
                        sha256=i['sha256'],
                        url=i['url'],
                        fields=list(fields),
                    )
                )
            elif i['kind'] == 'report':
                guards.append(
                    dict(
                        symbol=i['symbol'],
                        day=day,
                        periods=[i['quarter']],
                        sha256=i['sha256'],
                        url=i['url'],
                        fields=list(fields),
                        only_if_version_absent=True,
                    )
                )
            if (
                i['quarter']
                and i['quarter'].endswith('q4')
                and m.get('explicit_cas')
                and any(c['currency_confirmation'] == 'explicit' for c in r['observations'])
                and not m.get('alternative_basis')
            ):
                basis[i['symbol']] = dict(day=day, sha256=i['sha256'])
    # 保留旧46字段完整证据；新版可补充相同格的佐证，金额冲突交由 evidence_index 隔离。
    opening_docs = {
        r['item']['sha256'] for r in parsed if r['diagnostics'].get('opening_comparisons_excluded')
    }
    certified_ends = {
        (r['document_sha256'], r['field'], r['report_period'])
        for r in observations
        if r.get('statement') == 'balance' and r['column'] == 'comparative'
    }
    previous = [
        (
            row | {'evidence_issue': 'opening_comparison_period_unconfirmed'}
            if (
                row['document_sha256'] in opening_docs
                and row.get('statement') == 'balance'
                and row['column'] == 'comparative'
                and (row['document_sha256'], row['field'], row['report_period']) not in certified_ends
            )
            else row
        )
        for row in previous
    ]
    dedup = {}
    for row in [*previous, *observations]:
        key = tuple(
            row[k]
            for k in (
                'stock_code',
                'report_period',
                'disclosure_date',
                'field',
                'document_sha256',
                'pdf_page',
                'column',
                'amount_cny',
            )
        )
        if (
            key not in dedup
            or dedup[key]['accounting_standard'] == 'unspecified'
            and row['accounting_standard'] == 'PRC_CAS'
        ):
            dedup[key] = row
    return list(dedup.values()), guards, outcomes


def extract_campaign(settings, config_path, inventory_path):
    plan, root, base = campaign(settings, config_path)
    if inventory_path is None or inventory_path.resolve().parent != root.resolve():
        raise ValueError('需要同一预设范围的明确 --inventory')
    inventory = read_json(inventory_path)
    reader = FrozenReader(settings)
    if reader.json(inventory['plan']) != plan:
        raise ValueError('公告清单使用的证券范围不符')
    expected = [code for wave in plan['issuer_waves'] for issuer in wave for code in issuer['codes']]
    if [i['symbol'] for i in inventory['issuers']] != expected:
        raise ValueError('公告目录改变证券分母')
    fields = plan['config']['core_fields']
    sources, version = parser_identity(fields)
    per_file = settings.reports / 'financial_pdf_parses_v2' / version
    per_file.mkdir(parents=True, exist_ok=True)
    previous = base['dependencies']['evidence']
    old_obs = reader.json(previous['observations'])
    old_path = reader.file(previous['documents'])
    docs = {
        (d['symbol'], d['announced_on'], d['url']): d
        | {'file': (old_path.parent / d['file']).relative_to(settings.warehouse).as_posix()}
        for d in read_json(old_path)['files']
    }
    jobs = []
    unavailable = []
    for entry in inventory['issuers']:
        if entry['status'] != 'complete':
            unavailable.append(entry)
            continue
        directory = reader.json(entry['inventory'])
        reader.file(directory['catalog'])
        for item in directory['documents']:
            if item['status'] != 'ready':
                unavailable.append(item)
                continue
            docs[(item['symbol'], item['announced_on'], item['url'])] = item
            key = document_key(item)
            jobs.append(
                (within_root(settings.warehouse, item['file']), item, fields, per_file / (key + '.json'))
            )
    reviewed = {(j[1]['symbol'], j[1]['announced_on'], j[1]['sha256']) for j in jobs}
    for original in docs.values():
        if (
            original['symbol'] in expected
            and 'kind' not in original
            and (original['symbol'], original['announced_on'], original['sha256']) not in reviewed
        ):
            item = original | dict(kind='report', status='ready', origin='baseline_cached_review')
            jobs.append(
                (
                    within_root(settings.warehouse, item['file']),
                    item,
                    fields,
                    per_file / (document_key(item) + '.json'),
                )
            )
    deps = dict(inventory=file_reference(settings, inventory_path), baseline=previous, parser_version=version)
    folder = root / ('evidence-' + fingerprint(deps))
    folder.mkdir(exist_ok=True)
    with exclusive_file_lock(folder / 'extract.lock'):
        dest = folder / 'observations.json'
        if dest.is_file():
            return dest
        with ProcessPoolExecutor(max_workers=5) as pool:
            parsed = []
            for i, result in enumerate(pool.map(parse_document, jobs, chunksize=2), 1):
                parsed.append(result)
                if i % 100 == 0:
                    print('parsed', i, '/', len(jobs), flush=True)
        facts, guards, details = resolve_documents(parsed, old_obs['observations'], fields)
        for item in unavailable:
            if item.get('kind') in (
                'report',
                'corrected_report',
                'correction_notice',
                'unassigned_correction',
            ):
                guards.append(
                    dict(
                        symbol=item['symbol'],
                        day=item['announced_on'],
                        periods=[item['quarter']] if item['quarter'] else [],
                        sha256=None,
                        url=item['url'],
                        fields=list(fields),
                        only_if_version_absent=item['kind'] == 'report',
                    )
                )
        doc_path = folder / 'documents.json'
        evidence = dict(file_root='warehouse', files=sorted(docs.values(), key=lambda d: d['url']))
        audit = folder / 'parse_results.json'
        for path, obj in [
            (doc_path, evidence),
            (audit, dict(documents=details, unavailable=unavailable, correction_guards=guards)),
        ]:
            if not path.exists():
                json_new(path, obj)
            elif read_json(path) != obj:
                raise ValueError('中断恢复的原公告证据不一致')
        json_new(
            dest,
            dict(
                kind=old_obs['kind'],
                documents_file=doc_path.name,
                documents_sha256=sha256(doc_path),
                extractor_sha256=version,
                parser_sources=sources,
                dependencies=deps,
                parse_audit=file_reference(settings, audit),
                observations=facts,
                independent_single_quarters=old_obs['independent_single_quarters'],
            ),
        )
    return dest
