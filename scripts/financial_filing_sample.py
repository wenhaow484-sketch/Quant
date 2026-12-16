"""下载有界的独立发行人公告样本，仅访问巨潮公开 HTTPS，不读取供应商账号。"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.financial_disclosure import quarterly_control, read_statements
from quant_core.infra.artifacts import json_new
from quant_core.infra.hashing import sha256
from quant_core.locking import exclusive_file_lock

WEEK = '2025-03-15~2025-03-21'
EXAMPLES = [
    ('600519.SH', '2022q4', '2023-03-31/1216281757'),
    ('600519.SH', '2023q3', '2023-10-21/1218110141'),
    ('600519.SH', '2023q4', '2024-04-03/1219506510'),
    ('600519.SH', '2024q3', '2024-10-26/1221523519'),
    ('600519.SH', '2024q4', '2025-04-03/1222993920'),
    ('000001.SZ', '2023q3', '2023-10-25/1218135621'),
    ('000001.SZ', '2024q4', '2025-03-15/1222806505'),
    ('601318.SH', '2024q3', '2024-10-22/1221451424'),
]


def discover(session):
    found = {}
    for column in ('sse', 'szse'):
        page = 1
        while True:
            response = session.post(
                'https://www.cninfo.com.cn/new/hisAnnouncement/query',
                data=dict(
                    column=column,
                    tabName='fulltext',
                    category='category_ndbg_szsh',
                    pageNum=page,
                    pageSize=30,
                    seDate=WEEK,
                    isHLtitle='false',
                ),
                allow_redirects=False,
                timeout=25,
            )
            response.raise_for_status()
            data = response.json()
            for item in data['announcements'] or []:
                code, title, url = item['secCode'], item['announcementTitle'], item['adjunctUrl']
                if not re.fullmatch(r'(?:[036]\d{5})', code):
                    continue
                if not re.search(r'2024\s*年\s*年度报告\s*$', title):
                    continue
                if not re.fullmatch(r'finalpage/2025-03-\d{2}/\d+\.[pP][dD][fF]', url):
                    continue
                announced = datetime.fromtimestamp(
                    item['announcementTime'] / 1000, ZoneInfo('Asia/Shanghai')
                ).date()
                if str(announced) != url.split('/')[1]:
                    raise ValueError('巨潮目录和公告URL日期不一致')
                symbol = code + ('.SH' if code.startswith('6') else '.SZ')
                found[(symbol, url)] = dict(
                    symbol=symbol,
                    quarter='2024q4',
                    title=title,
                    announced_on=str(announced),
                    url='https://static.cninfo.com.cn/' + url,
                )
            if not data.get('hasMore') or page >= data['totalpages']:
                break
            page += 1
            time.sleep(0.25)
    # 固定窗口、按代码哈希抽样；不读取金额、标签或收益做选择。
    order = sorted({k[0] for k in found}, key=lambda s: hashlib.sha256(s.encode()).hexdigest())
    records = [v for (s, _), v in found.items() if s in order[:36]]
    for symbol, quarter, suffix in EXAMPLES:
        url = 'https://static.cninfo.com.cn/finalpage/' + suffix + '.PDF'
        if not any(x['url'].lower() == url.lower() for x in records):
            records.append(
                dict(
                    symbol=symbol,
                    quarter=quarter,
                    announced_on=suffix.split('/')[0],
                    url=url,
                    title='具名原公告样本',
                )
            )
    return dict(window=WEEK, unique_annual_issuers=len(order), files=records)


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, help='独立财务公告扩展配置')
    parser.add_argument('--inventory', type=Path, help='已完成的不可变公告目录清单')
    parser.add_argument('--warm-cache', action='store_true', help='仅离线解析已采集的证券，不发布证据')
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--extract', action='store_true', help='离线用已安装的 PyMuPDF 从合并报表提取对账列')
    parser.add_argument(
        '--supplement', action='store_true', help='含独立单季、TTM和平均资产对账所需的早期财报'
    )
    args = parser.parse_args()
    if args.campaign:
        from quant_core.financial_filing_campaign import campaign, collect_public
        settings = load_settings()
        if args.warm_cache:
            from quant_core.financial_expansion_evidence import warm_campaign
            if not args.write:
                parser.error('保存逐文件解析缓存须显式 --write')
            print(warm_campaign(settings,args.campaign))
        elif args.extract:
            from quant_core.financial_expansion_evidence import extract_campaign
            if not args.write:
                parser.error('解析并保存逐字段证据须显式 --write')
            print(extract_campaign(settings,args.campaign,args.inventory))
        elif args.write:
            print(collect_public(settings,args.campaign))
        else:
            plan, directory, _ = campaign(settings,args.campaign)
            print(directory, [len(w) for w in plan['issuer_waves']])
        return
    if not args.write:
        print(WEEK, '最多36个发行人，加上具名普通/银行/保险样本')
        return
    root = load_settings().reports / 'financial_filings_v1' / 'march_annual_sample_v1'
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / ('documents-prehistory-yoy.json' if args.supplement else 'documents.json')
    if args.extract:
        import fitz
        from quant_core import financial_disclosure, financial_fields
        from quant_core.infra.hashing import fingerprint

        sources = dict(
            parser=sha256(financial_disclosure.__file__),
            fields=sha256(financial_fields.__file__),
            pymupdf=fitz.VersionBind,
        )
        implementation = fingerprint(sources)
        path = root / ('observations-' + sha256(manifest)[:12] + '-' + implementation + '.json')
        with exclusive_file_lock(root / 'sample.lock'):
            records, controls = [], []
            for item in json.loads(manifest.read_text(encoding='utf-8'))['files']:
                pdf = root / item['file']
                if sha256(pdf) != item['sha256']:
                    raise ValueError('原公告摘要变化')
                with fitz.open(pdf) as document:
                    records.extend(read_statements(document, item))
                    controls.extend(quarterly_control(document, item))
            result = dict(
                kind='independent_consolidated_filing_cells_v1',
                documents_file=manifest.name,
                documents_sha256=sha256(manifest),
                extractor_sha256=implementation,
                parser_sources=sources,
                observations=records,
                independent_single_quarters=controls,
            )
            if not path.exists():
                json_new(path, result)
            elif json.loads(path.read_text(encoding='utf-8')) != result:
                raise ValueError('相同解析版本的原公告证据不一致')
        print(path, len(records), 'source cells')
        return
    with exclusive_file_lock(root / 'sample.lock'), requests.Session() as session:
        index = root / 'selection.json'
        if not index.exists():
            json_new(index, discover(session))
        selected = json.loads(index.read_text(encoding='utf-8'))
        if args.supplement:
            for quarter, suffix in [
                ('2022q2', '2022-08-03/1214203817'),
                ('2022q3', '2022-10-17/1214804759'),
                ('2023q1', '2023-04-26/1216595064'),
                ('2023q2', '2023-08-03/1217453695'),
            ]:
                selected['files'].append(
                    dict(
                        symbol='600519.SH',
                        quarter=quarter,
                        announced_on=suffix.split('/')[0],
                        url='https://static.cninfo.com.cn/finalpage/' + suffix + '.PDF',
                        title='季度/平均资产前史对账',
                    )
                )
        for item in selected['files']:
            url = item['url']
            if not re.fullmatch(r'https://static\.cninfo\.com\.cn/finalpage/[0-9-]+/\d+\.[pP][dD][fF]', url):
                raise ValueError('仅限巨潮固定HTTPS原公告')
            path = root / (url.split('/')[-1].lower())
            if not path.exists():
                response = session.get(url, allow_redirects=False, timeout=45)
                response.raise_for_status()
                if not response.content.startswith(b'%PDF') or b'%%EOF' not in response.content[-2048:]:
                    raise ValueError('原公告不是完整PDF')
                temp = path.with_suffix('.partial')
                temp.write_bytes(response.content)
                temp.rename(path)
                time.sleep(0.25)
            item.update(file=path.name, sha256=sha256(path), bytes=path.stat().st_size)
        if manifest.exists():
            if json.loads(manifest.read_text(encoding='utf-8')) != selected:
                raise ValueError('官方样本发生变化，须新建版本')
        else:
            json_new(manifest, selected)
        print(manifest, len(selected['files']), 'PDFs')


if __name__ == '__main__':
    main()
