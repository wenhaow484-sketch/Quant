"""按历史代码翻交易所公告目录。保留所有标题后才用固定规则筛选报告和更正。"""

from datetime import date, timedelta
import re
import time
from urllib.parse import urlsplit

import requests


def exchange_directory(code, cfg, metrics, classify, *, channel='listedNotice_disc'):
    sh = code.endswith('.SH')
    root = 'https://www.sse.com.cn' if sh else 'https://www.szse.cn'
    url = (
        'https://query.sse.com.cn/security/stock/queryCompanyBulletinNew.do'
        if sh
        else root + '/api/disc/announcement/annList'
    )
    found, scans = {}, []
    with requests.Session() as client:
        client.headers.update(
            {
                'Referer': root
                + '/disclosure/'
                + ('listedinfo/announcement/' if sh else 'listed/notice/index.html')
            }
        )

        def get_page(start, end, page, size):
            data = (
                {
                    'isPagination': 'true',
                    'START_DATE': str(start),
                    'END_DATE': str(end),
                    'SECURITY_CODE': code[:6],
                    'TITLE': '',
                    'BULLETIN_TYPE': '',
                    'stockType': '',
                    'pageHelp.pageNo': page,
                    'pageHelp.pageSize': size,
                    'pageHelp.cacheSize': 1,
                    'pageHelp.beginPage': page,
                    'pageHelp.endPage': page,
                }
                if sh
                else {
                    'seDate': [str(start), str(end)],
                    'stock': [code[:6]],
                    'channelCode': [channel],
                    'pageSize': size,
                    'pageNum': page,
                }
            )
            for attempt in range(3):
                metrics['requests'] += 1
                try:
                    result = (
                        client.get(url, params=data, timeout=(8, 35), allow_redirects=False)
                        if sh
                        else client.post(url, json=data, timeout=(8, 35), allow_redirects=False)
                    )
                    metrics['response_bytes'] += len(result.content)
                    if result.status_code in (403, 429):
                        raise PermissionError('exchange_directory_denied_' + str(result.status_code))
                    result.raise_for_status()
                    body = result.json()
                    if sh:
                        page_info = body['pageHelp']
                        return int(page_info['total']), page_info['data'] or []
                    return int(body['announceCount']), body['data'] or []
                except (requests.RequestException, ValueError, KeyError) as exc:
                    if attempt == 2:
                        raise ValueError('exchange_directory_' + type(exc).__name__) from None
                    time.sleep(1 + attempt)

        def scan(start, end):
            seen_groups = set()
            seen_documents = set()
            page, size = 1, 50
            while True:
                total, rows = get_page(start, end, page, size)
                if page == 1:
                    expected = total
                    if total > 900 and start < end:
                        mid = start + (end - start) // 2
                        scan(start, mid)
                        scan(mid + timedelta(days=1), end)
                        return
                if total != expected:
                    raise ValueError('directory_total_changed')
                flat = []
                for group in rows:
                    group = group if isinstance(group, list) else [group]
                    signature = (
                        tuple(
                            sorted(
                                (str(r.get('ORG_BULLETIN_ID', '')), r.get('URL', ''), r.get('TITLE', ''))
                                for r in group
                            )
                        )
                        if sh
                        else group[0]['id']
                    )
                    seen_groups.add(signature)
                    flat.extend(group)
                for row in flat:
                    codes = [row['SECURITY_CODE']] if sh else row['secCode']
                    if code[:6] not in codes:
                        raise ValueError('directory_returned_unrequested_issuer')
                    day = row['SSEDATE'] if sh else row['publishTime'][:10]
                    if not str(start) <= day <= str(end):
                        raise ValueError('directory_date_outside_window')
                    title = row['TITLE'] if sh else row['title']
                    quarter, kind = classify(title)
                    rel = (row['URL'] if sh else row['attachPath']) or ''
                    host = 'https://www.sse.com.cn' if sh else 'https://disc.static.szse.cn'
                    full = host + rel if rel.startswith('/') and not rel.startswith('//') else rel
                    address = urlsplit(full)
                    safe = (
                        address.scheme == 'https'
                        and address.netloc == urlsplit(host).netloc
                        and not address.query
                        and not address.fragment
                        and address.path.lower().endswith('.pdf')
                    )
                    key = (str(row.get('ORG_BULLETIN_ID', '')) + '|' + rel) if sh else str(row['id'])
                    seen_documents.add(key)
                    found[key] = dict(
                        symbol=code,
                        announced_on=day,
                        title=title,
                        quarter=quarter,
                        kind=kind,
                        announcement_id=key,
                        publisher_id=None if sh else row.get('annId'),
                        catalog_file=rel,
                        url=full if safe else None,
                        url_date_matches=safe and '/' + day + '/' in address.path,
                    )
                if len(seen_groups) == expected:
                    scans.append(
                        dict(
                            start=str(start),
                            end=str(end),
                            total_groups=total,
                            documents=len(seen_documents),
                            pages=page,
                        )
                    )
                    break
                if not rows or page > max(2, expected // max(1, len(rows)) + 3) or page > 100:
                    raise ValueError('exchange_pagination_incomplete')
                page += 1
                time.sleep(0.35)

        start, end = date.fromisoformat(cfg['disclosure_from']), date.fromisoformat(cfg['disclosure_to'])
        if sh:
            for year in range(start.year, end.year + 1):
                scan(max(start, date(year, 1, 1)), min(end, date(year, 12, 31)))
        else:
            scan(start, end)
    return dict(
        symbol=code,
        source=url,
        scans=scans,
        entries=sorted(found.values(), key=lambda r: (r['announced_on'], r['announcement_id'])),
        metrics=dict(metrics),
    )
