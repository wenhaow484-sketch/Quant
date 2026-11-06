"""配置驱动的公开公告目录和不可变PDF缓存。证券分母来自冻结财务仓库。"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from threading import Lock, local
import time
from urllib.parse import urlsplit

import duckdb
import requests

from .bulk_month import fingerprint
from .config import PROJECT_ROOT, within_root
from .financial_warehouse import read_core
from .financial_exchange_directory import exchange_directory
from .financial_publication_index import official_copies
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

LOCAL = local()
PDF_LOCK = Lock()
LAST_PDF = {}
PAUSED = set()
QUARTERS = {'一': '1', '三': '3', '1': '1', '3': '3'}
TYPES = {'1': 'q1', '2': 'half', '3': 'q3', '4': 'annual'}
CHANGE = re.compile(r'更正|差错|修订|更新[版后稿]|补充(?:披露|公告|说明|后)|调整后')
REPORT = re.compile(
    r'(20\d{2})年?(?:度)?(?:第?([一三13])季(?:度)?(?:财务)?报告|半年度(?:财务)?报告|中期报告|(?:年度)?(?:财务)?报告|年报)'
)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def classify_title(title):
    title = re.sub(r'<[^>]*>|\s+', '', title)
    match = REPORT.search(title)
    change = bool(CHANGE.search(title))
    if not match:
        relevant = change and re.search(r'会计差错|财务报[表告]|定期报告|年[度半]?报|季[度]?报', title)
        return (None, 'unassigned_correction') if relevant else (None, 'other')
    term = match.group()
    q = QUARTERS[match[2]] if match[2] else '2' if '半年度' in term or '中期' in term else '4'
    period = match[1] + 'q' + q
    if re.search(
        r'摘要|英文|英语|English|审计报告|审核报告|鉴证报告|核查意见|问询|提示性公告|股东大会|独立意见|业绩预告|业绩快报|确认意见|董事会决议|监事会决议',
        title,
        re.I,
    ):
        return period, 'excluded_related'
    suffix = title[match.end() :].strip('：:')
    if ('关于' in title and not re.search(r'全文|报告正文', suffix)) or (
        '公告' in suffix and '全文' not in suffix
    ):
        return period, 'correction_notice' if change else 'excluded_related'
    if re.fullmatch(r'(?:[（(【].*?[)）】]|全文|正文|修订稿|更正版|更新后|修订版)*', suffix):
        return period, 'corrected_report' if change else 'report'
    return period, 'correction_notice' if change else 'excluded_related'


def campaign(settings, config_path):
    cfg = read_json(config_path)
    if (
        cfg['schema'] != 'financial_evidence_campaign_v2'
        or cfg['population'] != 'frozen_historical_security_union'
        or cfg['first_wave'] != 'all_baseline_B_issuers'
        or not all(type(n) is int and n > 0 for n in cfg['additional_batches'])
        or not set(cfg['report_types']) <= {'q1', 'q3', 'half', 'annual', 'correction'}
        or not all(re.fullmatch(r'20\d{2}q[1-4]', cfg[k]) for k in ('report_from', 'report_to'))
        or cfg['report_from'] > cfg['report_to']
        or date.fromisoformat(cfg['disclosure_from']) > date.fromisoformat(cfg['disclosure_to'])
    ):
        raise ValueError('公告范围配置无效')
    release = read_json(within_root(PROJECT_ROOT, cfg['baseline_release']))
    core_path = FrozenReader(settings).file(release['core'])
    core, _, cells, scope = read_core(settings, core_path)
    if cfg['disclosure_to'] > core['cutoff']:
        raise ValueError('公告窗口超过绑定的供应商快照')
    with duckdb.connect() as con:
        ids = con.execute(
            'SELECT security_id,stock_code FROM read_parquet(?) ORDER BY security_id,stock_code', [str(scope)]
        ).fetchall()
        admitted = {
            r[0]
            for r in con.execute(
                "SELECT DISTINCT security_id FROM read_parquet(?) WHERE admission_class='B'", [str(cells)]
            ).fetchall()
        }
    groups = {}
    for sid, code in ids:
        groups.setdefault(sid, []).append(code)
    if 'eligible_security_ids' in cfg:
        allow = cfg['eligible_security_ids']
        if (
            not isinstance(allow, list)
            or not allow
            or len(set(allow)) != len(allow)
            or set(allow) - groups.keys()
        ):
            raise ValueError('显式公司范围必须取自绑定的历史证券并集且不重复')
        groups = {sid: groups[sid] for sid in allow}
        admitted.intersection_update(allow)
    order = sorted(
        groups.keys() - admitted,
        key=lambda sid: (hashlib.sha256((cfg['order_salt'] + '|' + sid).encode()).hexdigest(), sid),
    )
    waves = [sorted(admitted)]
    for n in cfg['additional_batches']:
        waves.append(order[:n])
        order = order[n:]
    plan = dict(
        config=cfg,
        baseline=release['core'],
        scope=core['historical_scope'],
        issuer_waves=[[dict(security_id=k, codes=groups[k]) for k in wave] for wave in waves],
    )
    root = settings.reports / 'financial_filing_campaigns_v2' / fingerprint(plan)
    return plan, root, core


def session():
    if not hasattr(LOCAL, 'session'):
        LOCAL.session = requests.Session()
        LOCAL.session.headers.update({'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.cninfo.com.cn/'})
    return LOCAL.session


def pdf_bytes(url, metrics, cache):
    address = urlsplit(url)
    hosts = {'www.sse.com.cn', 'disc.static.szse.cn', 'static.cninfo.com.cn'}
    if (
        address.scheme != 'https'
        or address.netloc not in hosts
        or address.query
        or address.fragment
        or not address.path.lower().endswith('.pdf')
    ):
        raise ValueError('unverified_public_pdf_source')
    pause_file = cache / ('cooldown-' + address.netloc + '.json')
    for attempt in range(3):
        with PDF_LOCK:
            if address.netloc in PAUSED or (
                pause_file.exists() and time.time() - pause_file.stat().st_mtime < 1800
            ):
                raise PermissionError('public_pdf_host_paused')
            time.sleep(max(0, 1.55 - (time.monotonic() - LAST_PDF.get(address.netloc, 0))))
            LAST_PDF[address.netloc] = time.monotonic()
        metrics['requests'] += 1
        try:
            response = session().get(
                url,
                timeout=(10, 45),
                allow_redirects=False,
                headers={'Referer': 'https://' + address.netloc + '/'},
            )
            metrics['response_bytes'] += len(response.content)
            final_url = url
            if (
                response.status_code in (301, 302, 307, 308)
                and address.netloc == 'www.sse.com.cn'
                and response.headers.get('Location') == 'https://static.sse.com.cn' + address.path
            ):
                # 官网披露链接的唯一授权静态目标：HTTPS、同路径、无参数、无凭据，仅跟随一次。
                final_url = response.headers['Location']
                metrics['requests'] += 1
                response = session().get(final_url, timeout=(10, 45), allow_redirects=False)
                metrics['response_bytes'] += len(response.content)
            if response.status_code in (403, 429):
                with PDF_LOCK:
                    PAUSED.add(address.netloc)
                    if not pause_file.exists():
                        json_new(pause_file, dict(status=response.status_code, observed=utc_now()))
                    else:
                        pause_file.touch()
                raise PermissionError('public_pdf_denied_' + str(response.status_code))
            if response.status_code != 200:
                raise ValueError('public_http_' + str(response.status_code))
            return response.content, final_url
        except (requests.RequestException, ValueError) as exc:
            if attempt == 2:
                raise ValueError(
                    str(exc) if isinstance(exc, ValueError) else 'public_transport_error'
                ) from None
            time.sleep(1.5 * (attempt + 1))


def selected(item, cfg):
    if item['kind'] == 'unassigned_correction':
        return 'correction' in cfg['report_types']
    q = item['quarter']
    return (
        q is not None
        and cfg['report_from'] <= q <= cfg['report_to']
        and TYPES[q[-1]] in cfg['report_types']
        and (
            item['kind'] == 'report'
            or 'correction' in cfg['report_types']
            and item['kind'] in ('corrected_report', 'correction_notice')
        )
    )


def date_evidence(item):
    if not item['url']:
        return None
    match = re.search(r'/(\d{4}-\d{2}-\d{2})/', item['url'])
    if not match:
        return None
    days = (date.fromisoformat(item['announced_on']) - date.fromisoformat(match[1])).days
    if days == 0:
        return 'directory_and_storage_day_match'
    if days == 1 and item['url'].startswith(('https://disc.static.szse.cn/', 'https://www.sse.com.cn/')):
        # 交易所目录正式披露日较存储目录晚一天，取正式日并仍按次日可用；金额匹配也要求供应商同日同版。
        return 'official_disclosure_day_after_pdf_storage'
    return None


def collect_public(settings, config_path, *, workers=3):
    plan, root, core = campaign(settings, config_path)
    cfg = plan['config']
    modules = (
        'financial_filing_campaign.py',
        'financial_exchange_directory.py',
        'financial_publication_index.py',
    )
    sources = {n: sha256(Path(__file__).with_name(n)) for n in modules}
    root.mkdir(parents=True, exist_ok=True)
    old = within_root(settings.warehouse, core['dependencies']['evidence']['documents']['path'])
    old_files = {d['url'].lower(): (old.parent / d['file'], d['sha256']) for d in read_json(old)['files']}
    common = settings.reports / 'financial_public_pdf_cache_v2'
    common.mkdir(exist_ok=True)

    def one(code):
        directory = root / code
        directory.mkdir(exist_ok=True)
        catalog = directory / 'catalog.json'
        meters = Counter()
        attempts = directory / ('attempt-' + str(time.time_ns()) + '.json')
        try:
            if not catalog.exists():
                json_new(catalog, exchange_directory(code, cfg, meters, classify_title))
            items = []
            for raw in read_json(catalog)['entries']:
                quarter, kind = classify_title(raw['title'])
                item = raw | dict(quarter=quarter, kind=kind)
                if selected(item, cfg):
                    items.append(item)
            supplements = {}
            copies = {}
            copy_issue = 'second_official_copy_not_matched'
            if code.endswith('.SH'):
                try:
                    copies = official_copies(
                        code, items, cfg, directory / 'cninfo', meters, classify_title, read_json
                    )
                except (ValueError, PermissionError, requests.RequestException) as exc:
                    copy_issue = 'secondary_directory_' + type(exc).__name__
            if code.endswith('.SZ') and any('publisher_id' not in r for r in items):
                ids = directory / 'publication-ids-full-v2.json'
                if not ids.exists():
                    lookup = exchange_directory(code, cfg, meters, classify_title)
                    json_new(ids, {r['announcement_id']: r['publisher_id'] for r in lookup['entries']})
                supplements = read_json(ids)
            rows = []
            for item in items:
                url = item['url']
                rule = date_evidence(item)
                if not rule:
                    rows.append(item | dict(status='unverified_url_or_date'))
                    continue
                public_id = item.get('publisher_id') or supplements.get(item['announcement_id'])
                primary_name = hashlib.sha256(url.lower().encode()).hexdigest()
                if code.endswith('.SH') and not (common / (primary_name + '.json')).exists():
                    copy = copies.get(item['announcement_id'])
                    if not copy:
                        rows.append(item | dict(status=copy_issue))
                        continue
                    item = item | dict(
                        directory_url=url,
                        url=copy['url'],
                        second_catalogue_title=copy['title'],
                        second_catalogue_rule=copy['rule'],
                    )
                    url = copy['url']
                if (
                    code.endswith('.SZ')
                    and re.fullmatch(r'[0-9]{8,14}', str(public_id))
                    and not (common / (primary_name + '.json')).exists()
                ):
                    # 同一公告的发行人公开原件；annId来自深交所。URL、原目录和实际文件摘要全部留存。
                    mirror = (
                        'https://static.cninfo.com.cn/finalpage/'
                        + item['announced_on']
                        + '/'
                        + str(public_id)
                        + '.PDF'
                    )
                    item = item | dict(directory_url=url, publisher_id=public_id, url=mirror)
                    url = mirror
                cached = old_files.get(url.lower())
                try:
                    if cached:
                        path, expected = cached
                        if sha256(path) != expected:
                            raise ValueError('prior_pdf_hash_mismatch')
                        digest = expected
                        meters['baseline_pdf_hits'] += 1
                    else:
                        name = hashlib.sha256(url.lower().encode()).hexdigest()
                        path = common / (name + '.pdf')
                        receipt = common / (name + '.json')
                        with exclusive_file_lock(common / (name + '.lock')):
                            if receipt.exists():
                                digest = read_json(receipt)['sha256']
                                if sha256(path) != digest:
                                    raise ValueError('cached_pdf_hash_mismatch')
                                meters['cached_pdf_hits'] += 1
                            else:
                                content, final_url = pdf_bytes(url, meters, common)
                                if not content.startswith(b'%PDF') or b'%%EOF' not in content[-2048:]:
                                    raise ValueError('invalid_pdf')
                                digest = hashlib.sha256(content).hexdigest()
                                if path.exists():
                                    if sha256(path) != digest:
                                        raise ValueError('interrupted_pdf_conflict')
                                else:
                                    partial = common / (name + '-' + str(time.time_ns()) + '.partial')
                                    partial.write_bytes(content)
                                    partial.rename(path)
                                json_new(
                                    receipt,
                                    dict(
                                        url=url,
                                        resolved_url=final_url,
                                        sha256=digest,
                                        bytes=len(content),
                                        received_at=utc_now(),
                                    ),
                                )
                                meters['new_pdfs'] += 1
                    rows.append(
                        item
                        | dict(
                            status='ready',
                            date_evidence=rule,
                            file=path.relative_to(settings.warehouse).as_posix(),
                            sha256=digest,
                            bytes=path.stat().st_size,
                        )
                    )
                except (ValueError, PermissionError, requests.RequestException) as exc:
                    rows.append(item | dict(status=str(exc)[:100]))
            out = dict(symbol=code, catalog=file_reference(settings, catalog), documents=rows)
            inventory = directory / ('documents-' + fingerprint(out) + '.json')
            if not inventory.exists():
                json_new(inventory, out)
            ready = sum(x['status'] == 'ready' for x in rows)
            result = dict(
                symbol=code,
                inventory=file_reference(settings, inventory),
                status='complete',
                selected_pdfs=len(rows),
                ready_pdfs=ready,
                pdf_status='complete' if ready == len(rows) else 'partial',
            )
        except (ValueError, PermissionError, requests.RequestException) as exc:
            result = dict(symbol=code, status='directory_failed', reason=str(exc)[:120])
        json_new(attempts, result | dict(metrics=dict(meters), finished=utc_now()))
        print(code, result['status'], dict(meters), flush=True)
        return result

    with exclusive_file_lock(root / 'campaign.lock'):
        if not (root / 'plan.json').exists():
            json_new(root / 'plan.json', plan)
        reports = []
        for wave in plan['issuer_waves']:
            codes = [c for issuer in wave for c in issuer['codes']]
            with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as pool:
                reports.extend(pool.map(one, codes))
        if sources != {n: sha256(Path(__file__).with_name(n)) for n in modules}:
            raise ValueError('采集期间规则变化，须从已缓存原件重放后发布新清单')
        inventory = dict(
            plan=file_reference(settings, root / 'plan.json'),
            issuers=reports,
            implementation=sources,
        )
        manifest = root / ('inventory-' + fingerprint(inventory) + '.json')
        if not manifest.exists():
            json_new(manifest, inventory)
        return manifest
