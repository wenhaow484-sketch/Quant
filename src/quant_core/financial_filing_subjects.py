"""把正式报告主体与历史代码相连。金融金额、当前上市名单均不参与识别。"""
from collections import defaultdict
import json
from pathlib import Path
import re
import unicodedata

from .bulk_month import fingerprint
from .config import PROJECT_ROOT, within_root
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .replay_inputs import FrozenReader


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def previous_release(settings):
    release = read(PROJECT_ROOT / 'config/financial_release_v2.json')
    reader = FrozenReader(settings)
    return release, reader.json(release['core'])


def subject_location(settings, core):
    deps = dict(documents=core['dependencies']['evidence']['documents'], implementation=sha256(__file__))
    return settings.reports / 'financial_filing_subjects_v3' / fingerprint(deps) / 'subjects.json', deps


def signature(pdf):
    # 只读封面和前部公司信息。代码必须紧跟股票/公司/证券代码的标签。
    def lines(page):
        return [re.sub(r'\s+', '', unicodedata.normalize('NFKC', s)) for s in page.get_text().splitlines()]

    cover = lines(pdf[0])
    names = set()
    for line in cover:
        match = re.match(r'^([\u4e00-\u9fffA-Za-z（）()·]{3,48}?(?:股份有限公司|集团有限公司))'
                         r'(?:$|20\d{2}年|二[〇零○]|第)', line)
        if match:
            names.add(match[1])
    text = ''.join(cover)
    for page in range(1, min(12, len(pdf))):
        text += ''.join(lines(pdf[page]))
    codes = set(re.findall(r'(?:证券代码|股票代码|公司代码|A股代码)[:：]?([036]\d{5})(?!\d)', text))
    return sorted(names), sorted(codes)


def subjects(settings):
    _, core = previous_release(settings)
    dest, deps = subject_location(settings, core)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(dest.parent / 'build.lock'):
        if dest.exists():
            return dest
        import fitz

        docs = FrozenReader(settings).json(deps['documents'])['files']
        cache, known = {}, defaultdict(set)
        output = []
        for d in sorted(docs, key=lambda r: (r['announced_on'], r['symbol'], r['url'])):
            if d.get('kind') not in (None, 'report', 'corrected_report'):
                continue
            code, digest = d['symbol'][:6], d['sha256']
            path = within_root(settings.warehouse, d['file'])
            if digest not in cache:
                if sha256(path) != digest:
                    raise ValueError('原件哈希不符')
                with fitz.open(path) as pdf:
                    cache[digest] = signature(pdf)
            names, codes = cache[digest]
            # 首部有其他发行人代码时，不用目录代码或同名额推翻正文。
            if codes:
                status = 'labelled_stock_code' if codes == [code] else 'issuer_code_conflict'
            elif len(names) == 1 and (code, names[0]) in known:
                status = 'prior_confirmed_cover_name'
            else:
                status = 'issuer_unconfirmed'
            if status == 'labelled_stock_code' and len(names) == 1:
                known[code, names[0]].add(d['announced_on'])
            stamp, receipt_sha = None, None
            receipt = path.with_suffix('.json')
            if receipt.is_file():
                r = read(receipt)
                if r.get('sha256') != digest or r.get('url', '').lower() != d['url'].lower():
                    raise ValueError('原件取得收据绑定不同')
                stamp, receipt_sha = r['received_at'], sha256(receipt)
            output.append(dict(symbol=d['symbol'], day=d['announced_on'], document_sha256=digest,
                source_url=d['url'], kind=d.get('kind') or 'legacy_report', filing_period=d['quarter'],
                status=status, cover_names=names, labelled_codes=codes, received_at=stamp,
                receipt_sha256=receipt_sha, read_at=utc_now()))
        json_new(dest, dict(dependencies=deps, pymupdf=fitz.VersionBind, documents=output))
    return dest
