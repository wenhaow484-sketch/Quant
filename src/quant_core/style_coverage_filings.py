"""从已经存档的发行人年度披露提取普通股利润的具名金额行。"""
from decimal import Decimal
from pathlib import Path
import re
import unicodedata

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

NAME = 'style_coverage_v3'
LABEL = '分红年度合并报表中归属于上市公司普通股股东的净利润'
NUMBER = re.compile(r'[-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?')


def compact_columns(text):
    normalized=unicodedata.normalize('NFKC',text)
    return re.sub(r'\s+','',re.sub(r'(?<=\d)\s+(?=[−(+-]?\d)','|',normalized))


def ordinary_profit(text):
    """只认当年分红方案的元金额表。同页每股收益和百分比不能充当利润。"""
    t = compact_columns(text)
    if '本报告期利润分配' not in t or not re.search(r'单位[:：]元(?:币种[:：]人民币)', t):
        return None
    start = t.find('现金分红金额(含税)')
    if start < 0:
        return None
    t = t[start + len('现金分红金额(含税)'):]
    end = re.search(r'(?:现金分红金额)?占合并报表中归属于上市公司普通股|现金分红比例', t)
    if end is None:
        return None
    block = t[:end.start()]
    anchor = re.search(r'(?:分红年度)?合并报表中', block)
    if not anchor:
        return None
    row = block[anchor.start():]
    nums = NUMBER.findall(row)
    if NUMBER.sub('', row) not in (LABEL,LABEL.removeprefix('分红年度')) or len(nums) != 1:
        return None
    return str(Decimal(nums[0].replace(',', '').replace('−', '-')))


def bank_allocation(pages, period):
    """平安银行累计每股收益附注和精确到元的实际分配表必须同时成立。"""
    texts = [compact_columns(page) for page in pages]
    quarter=int(period[-1])
    if quarter not in (1,3):
        return None
    declared = None
    for i,page in enumerate(texts):
        pat = r'每股收益.{0,40}归属于本行股东的净利润.{0,12}扣除了已发放的优先股股息([\d.]+)亿元和永续债利息([\d.]+)亿元'
        match = re.search(pat,page)
        if match:
            declared=(i+1,*(Decimal(x)*100000000 for x in match.groups()))
    if not declared:
        return None
    for i,page in enumerate(texts):
        if not re.search(r'1[-—至]'+str(quarter*3)+r'月累计',page):
            continue
        found=[re.search(label+r'\(元\)([\d,]+(?:\.\d+)?)',page) for label in ('支付的优先股股利','支付的永续债利息')]
        if all(found):
            components=[Decimal(m[1].replace(',','')) for m in found]
            if tuple(components)==declared[1:]:
                return i+1, str(sum(components)),declared[0],list(map(str,components))
    return None


def annual_allocation(text,year):
    """同页核对归母利润、两类扣减、普通股利润及当年/上年两列表头。"""
    text=unicodedata.normalize('NFKC',text)
    simple=re.sub(r'\s+','',text)
    if ('金额单位均为人民币百万元' not in simple or f'{year}年度{year-1}年度' not in simple):
        return None
    money=r'(\(?-?[\d,]+(?:\.\d+)?\)?)'
    labels=['归属于母公司股东的本年净利润','(?:减:)?母公司优先股宣告股息','母公司永续债利息','归属于母公司普通股股东的净利润']
    values=[]
    for name in labels:
        found=re.findall(r'^\s*'+name+r'\s+'+money+r'\s+'+money+r'\s*$',text,re.M)
        if len(found)!=1:
            return None
        val=found[0][0].replace(',','').replace('(','-').replace(')','')
        values.append(Decimal(val)*1000000)
    parent,preferred,perpetual,ordinary=values
    if preferred<=0 and perpetual<=0 and parent+preferred+perpetual==ordinary:
        return str(-preferred-perpetual),[str(-preferred),str(-perpetual)]
    return None


def extract(settings):
    import fitz

    r = FrozenReader(settings)
    subjects = read(PROJECT_ROOT/'config/financial_release_v3.json')['filing_subjects']
    idx = r.json(subjects)
    files = {f['sha256']: f for f in r.json(idx['dependencies']['documents'])['files']}
    deps = dict(subjects=subjects, documents=idx['dependencies']['documents'],
                parser=sha256(Path(__file__)), pymupdf=fitz.VersionBind)
    folder = settings.reports/NAME/'filings'/fingerprint(deps)
    path = folder/'manifest.json'
    with exclusive_file_lock(settings.state/'style-coverage-v3-filings.lock'):
        if path.exists():
            r.file(read(path)['facts'])
            return file_reference(settings, path)
        rows, inventory = [], []
        for item in idx['documents']:
            period = item['filing_period']
            bank=item['symbol']=='000001.SZ'
            if (not period or not '2019q1' <= period <= '2026q3'
                    or not (bank or period.endswith('q4') and item['symbol'].endswith('.SH'))
                    or item['kind'] not in ('report','corrected_report')
                    or item['status'] not in ('labelled_stock_code','prior_confirmed_cover_name')):
                continue
            digest = item['document_sha256']
            raw = files[digest]
            dated=raw.get('url_date_matches') or raw.get('date_evidence')=='official_disclosure_day_after_pdf_storage'
            if not dated or item['day'] != raw['announced_on']:
                continue
            pdf = r.file(dict(path=raw['file'],sha256=digest))
            hits = []
            mode='ordinary_profit'
            note_page,allocations=None,None
            with fitz.open(pdf) as doc:
                if bank:
                    row=bank_allocation([p.get_text('text',sort=True) for p in doc.pages(0,min(12,len(doc)))],period)
                    if row:
                        page,value,note_page,allocations=row
                        hits.append((page,value))
                        mode='distribution'
                    if period.endswith('q4'):
                        for page in range(max(0,len(doc)-14),len(doc)):
                            match=annual_allocation(doc[page].get_text('text',sort=True),int(period[:4]))
                            if match:
                                value,allocations=match
                                hits.append((page+1,value))
                                note_page,mode=page+1,'distribution'
                else:
                    for page in range(min(135, len(doc))):
                        value = ordinary_profit(doc[page].get_text('text', sort=True))
                        if value is not None:
                            hits.append((page+1,value))
            inventory.append(dict(pdf=digest, symbol=item['symbol'], period=period, day=item['day'], hits=len(hits)))
            if len(hits) == 1:
                page, value = hits[0]
                suffix=('03-31','06-30','09-30','12-31')[int(period[-1])-1]
                rows.append(dict(security_id=item['symbol'], period=period[:4]+'-'+suffix, day=item['day'],
                                 amount=value, document=digest, page=page, url=item['source_url'],
                                 received_at=item['received_at'], issuer_read_at=item['read_at'], unit='CNY',
                                 mode=mode,note_page=note_page,allocations=allocations,
                                 kind=item['kind'], issuer_check=item['status']))
        folder.mkdir(parents=True,exist_ok=True)
        raw = folder/'evidence.json'
        json_new(raw,dict(rows=rows,inventory=inventory))
        json_new(path,dict(dependencies=deps,facts=file_reference(settings,raw),documents=len(inventory),rows=len(rows),
                           extracted_at=utc_now()))
    return file_reference(settings,path)
