"""用第二个法定披露目录定位沪市原件，保留两个目录的同发行人、同日及文种证据。"""

from collections import defaultdict
from datetime import datetime
import re
from threading import Lock
import time
from zoneinfo import ZoneInfo

import requests

from .infra.artifacts import json_new

LOOKUP = 'https://www.cninfo.com.cn/new/information/topSearch/query'
DIRECTORY = 'https://www.cninfo.com.cn/new/hisAnnouncement/query'
TYPES = 'category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh'
LOCK = Lock()
NEXT = [0.0]
DENIED = [False]


def official_copies(code, items, config, cache, metrics, classify, read):
    cache.mkdir(exist_ok=True)
    with requests.Session() as session:
        session.headers.update({'Referer': 'https://www.cninfo.com.cn/'})

        def post(url, form):
            with LOCK:
                if DENIED[0]:
                    raise PermissionError('cninfo_directory_paused')
                time.sleep(max(0, NEXT[0] - time.monotonic()))
                NEXT[0] = time.monotonic() + 1.4
            metrics['requests'] += 1
            r = session.post(url, data=form, timeout=(8, 25), allow_redirects=False)
            metrics['response_bytes'] += len(r.content)
            if r.status_code in (403, 429):
                DENIED[0] = True
                raise PermissionError('cninfo_directory_denied_' + str(r.status_code))
            r.raise_for_status()
            return r.json()

        lookup = cache / 'issuer.json'
        if not lookup.exists():
            matches = post(LOOKUP, dict(keyWord=code[:6], maxSecNum=30, maxListNum=5))
            ids = sorted(
                {
                    x['orgId']
                    for x in matches
                    if x['code'] == code[:6] and re.fullmatch(r'[A-Za-z0-9]+', x['orgId'])
                }
            )
            json_new(lookup, ids)
        orgs = read(lookup)

        def load(start, end, category):
            dest = cache / (start + '_' + end + ('_periodic' if category else '_all') + '.json')
            if not dest.exists():
                found = {}
                for org in orgs:
                    page = 1
                    seen = set()
                    while True:
                        response = post(
                            DIRECTORY,
                            dict(
                                column='sse',
                                tabName='fulltext',
                                stock=code[:6] + ',' + org,
                                isHLtitle='false',
                                pageNum=page,
                                pageSize=30,
                                category=category,
                                seDate=start + '~' + end,
                            ),
                        )
                        items = response['announcements'] or []
                        total = int(response['totalAnnouncement'])
                        for raw in items:
                            if raw['secCode'] != code[:6]:
                                raise ValueError('secondary_directory_issuer_mismatch')
                            seen.add(str(raw['announcementId']))
                            day = (
                                datetime.fromtimestamp(
                                    raw['announcementTime'] / 1000, ZoneInfo('Asia/Shanghai')
                                )
                                .date()
                                .isoformat()
                            )
                            title = re.sub('<[^>]*>', '', raw['announcementTitle'])
                            if not start <= day <= end:
                                raise ValueError('secondary_directory_date_mismatch')
                            rel = raw['adjunctUrl'] or ''
                            if (
                                re.fullmatch(r'finalpage/\d{4}-\d{2}-\d{2}/\d+\.[pP][dD][fF]', rel)
                                and rel.split('/')[1] == day
                            ):
                                q, kind = classify(title)
                                found[rel] = dict(
                                    symbol=code,
                                    announced_on=day,
                                    title=title,
                                    quarter=q,
                                    kind=kind,
                                    url='https://static.cninfo.com.cn/' + rel,
                                )
                        if len(seen) == total:
                            break
                        if page * 30 >= total or page > 30 or not items:
                            raise ValueError('secondary_directory_truncated')
                        page += 1
                json_new(dest, list(found.values()))
            return read(dest)

        groups = defaultdict(list)
        for item in items:
            groups[item['announced_on']].append(item)
        initial = load(config['disclosure_from'], config['disclosure_to'], TYPES)

        def normalized(s,kind):
            title=re.sub(r'[\s：:（）()《》]', '', s).lower()
            # 两个目录有时只在公司简称前缀上不同。保留“正文/全文/修订版”等全部文种限定。
            start=re.search(r'20\d{2}年',title)
            return title[start.start():] if kind in ('report','corrected_report') and start else title

        def match(item, candidates):
            same = [
                x
                for x in candidates
                if x['announced_on'] == item['announced_on']
                and (x['quarter'], x['kind']) == (item['quarter'], item['kind'])
            ]
            exact = [x for x in same if normalized(x['title'],x['kind']) == normalized(item['title'],item['kind'])]
            if len(exact) == 1:
                return exact[0] | dict(rule='two_catalogues_title_day_issuer')
            peers = [
                x
                for x in groups[item['announced_on']]
                if (x['quarter'], x['kind']) == (item['quarter'], item['kind'])
            ]
            if len(same) == len(peers) == 1 and item['kind'] in ('report', 'corrected_report'):
                return same[0] | dict(rule='two_catalogues_unique_period_type_day_issuer')

        result = {}
        for day, batch in sorted(groups.items()):
            additions = None
            for item in batch:
                copy = match(item, initial)
                if not copy:
                    if additions is None:
                        try:
                            additions = load(day, day, '')
                        except (ValueError, PermissionError, requests.RequestException) as exc:
                            metrics['secondary_day_' + type(exc).__name__] += 1
                            additions = []
                    copy = match(item, additions)
                if copy:
                    result[item['announcement_id']] = copy
    return result
