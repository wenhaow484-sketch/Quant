"""用冻结计划重放公告选择，把正式目录、第二来源和本地原件一起绑定。"""

from collections import Counter

from .financial_filing_campaign import classify_title, read_json, selected
from .market_month import file_reference
from .replay_inputs import FrozenReader


def verify_selection(settings, inventory, plan):
    reader = FrozenReader(settings)
    config = plan['config']
    missing, kinds = Counter(), Counter()
    refs = []
    ready = set()
    directory_rows = 0
    checked = 0
    for issuer in inventory['issuers']:
        if issuer['status'] != 'complete':
            missing['directory_failed'] += 1
            continue
        report = reader.json(issuer['inventory'])
        path = reader.file(report['catalog'])
        directory = read_json(path)
        directory_rows += len(directory['entries'])
        expected = {}
        for row in directory['entries']:
            q, kind = classify_title(row['title'])
            row = row | dict(quarter=q, kind=kind)
            if selected(row, config):
                expected[row['announcement_id']] = row
        docs = report['documents']
        if len(docs) != len(expected) or {d['announcement_id'] for d in docs} != set(expected):
            raise ValueError('原目录重放与公告选择分母不一致')
        secondary = set()
        supplement = {}
        files = sorted((path.parent / 'cninfo').glob('*.json'))
        ids = path.parent / 'publication-ids-full-v2.json'
        for p in [*files, *([ids] if ids.is_file() else [])]:
            ref = file_reference(settings, p)
            data = reader.json(ref)
            refs.append(ref)
            if p == ids:
                supplement = data
            elif p.name != 'issuer.json':
                secondary.update((x['symbol'], x['announced_on'], x['title'], x['url']) for x in data)
        for d in docs:
            row = expected[d['announcement_id']]
            if any(d[k] != row[k] for k in ('symbol', 'announced_on', 'quarter', 'kind', 'title')):
                raise ValueError('公告身份、日期或文种偏离原目录')
            kinds[d['kind']] += 1
            if d['status'] != 'ready':
                missing[d['status']] += 1
                continue
            if 'second_catalogue_rule' in d:
                if (
                    d['symbol'],
                    d['announced_on'],
                    d['second_catalogue_title'],
                    d['url'],
                ) not in secondary or d['directory_url'] != row['url']:
                    raise ValueError('沪市原件与第二个正式目录不匹配')
            elif 'directory_url' in d:
                pub = row.get('publisher_id') or supplement.get(row['announcement_id'])
                mirror = f"https://static.cninfo.com.cn/finalpage/{d['announced_on']}/{pub}.PDF"
                if d['directory_url'] != row['url'] or mirror != d['url']:
                    raise ValueError('深市公告ID与正式目录原件不匹配')
            elif d['url'] != row['url']:
                raise ValueError('原件地址偏离正式目录')
            local = reader.file(dict(path=d['file'], sha256=d['sha256']))
            if local.stat().st_size != d['bytes']:
                raise ValueError('原件字节数不符')
            ready.add(d['sha256'])
            checked += 1
    return dict(
        directory_entries=directory_rows,
        selected_by_type=dict(kinds),
        unavailable=dict(missing),
        ready_entries=checked,
        unique_ready_pdfs=len(ready),
        secondary_catalogues=refs,
    )
