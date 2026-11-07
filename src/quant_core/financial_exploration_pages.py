"""独立排版引擎复核随机样本的异常单元格，保持原核验收据可重放。"""
from functools import lru_cache
from pathlib import Path
import re
import unicodedata

from .bulk_month import fingerprint
from .config import within_root
from .financial_filing_subjects import read
from .financial_page_checks import AMOUNT, HEADINGS, NAMES, SCALE, page_column
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


def direct_cell(pages, detail, item):
    field=detail['field']
    table=HEADINGS[field]
    lines=pages[-1].splitlines()
    for i,line in enumerate(lines):
        money=re.search(r'(?<!\S)('+AMOUNT+r'(?:\s+'+AMOUNT+r'){1,3})\s*$',line)
        if not money:
            continue
        label=''.join(line[:money.start()].split()) or (''.join(lines[i-1].split()) if i else '')
        label=re.sub('^[一二三四五六七八九十]+、','',label)
        if not re.fullmatch(re.escape(NAMES[field])+r'(?:\((?:净亏损|亏损).*|注释\d+)?',label):
            continue
        header=''.join((' '.join(pages[:-1])+' '+' '.join(lines[:i])).split())
        titles=list(re.finditer('(?:合并|母公司|本行)(?:年初[到至]报告期末)?'+table,header))
        if not titles or not titles[-1][0].startswith('合并'):
            return 'scope_unresolved'
        section=header[titles[-1].end():][:550]
        unit=re.search('单位(?:[:：]|均为|为)(?:人民币)?(百万元|万元|千元|元)',section)
        if not unit or unit[1]!=detail['unit']:
            return 'unit_unresolved'
        nums=re.findall(AMOUNT,money[1])
        if len(nums)==3 and '附注' in section and re.fullmatch(r'\d{1,2}',nums[0]):
            nums=nums[1:]
        ix=page_column(section,titles[-1][0],field,item['quarter'],detail['period'],detail['column'],len(nums))
        if ix is None:
            return 'period_unresolved'
        signed=float(nums[ix].replace(',','').replace('(','-').replace(')',''))*SCALE[unit[1]]
        return 'matched_original' if abs(signed-detail['original_cny'])<=.011 else 'independent_amount_disagreement'
    return 'labelled_row_unresolved'


def verify_pages(settings,audit_path):
    import pdfplumber
    reader=FrozenReader(settings)
    audit=read(audit_path)
    deps=dict(audit=file_reference(settings,audit_path),implementation=sha256(__file__),
              columns=sha256(Path(__file__).with_name('financial_page_checks.py')),engine='pdfplumber-'+pdfplumber.__version__)
    root=settings.reports/'financial_exploration_pages_v1'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            return dest
        @lru_cache(maxsize=100)
        def text(path,digest,page):
            if sha256(path)!=digest:
                raise ValueError('异常复核原件哈希不符')
            with pdfplumber.open(path,pages=range(max(1,page-4),page+1)) as pdf:
                return [unicodedata.normalize('NFKC',p.extract_text(layout=True) or '') for p in pdf.pages]
        result=[]
        for ref in audit['packages']:
            report=reader.json(ref)
            docs={d['item'].get('sha256'):d['item'] for d in report['documents']}
            for d in report['review']['details']:
                if d['status'] not in ('amount_difference','supplier_conflict','supplier_missing_field') and not d['status'].startswith('omitted_'):
                    continue
                item=docs[d['pdf_sha256']]
                pages=text(within_root(settings.warehouse,item['file']),d['pdf_sha256'],d['page'])
                result.append({k:d[k] for k in ('pdf_sha256','page','period','field','column','day')} |
                    dict(package_id=report['package']['package_id'],second_read=direct_cell(pages,d,item)))
        json_new(dest,dict(kind='financial_exploration_pages_v1',dependencies=deps,cells=result))
    return dest
