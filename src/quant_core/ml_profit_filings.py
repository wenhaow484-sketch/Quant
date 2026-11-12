"""按已冻结的优先清单取少量法定原件，原件、定位及解析结果仅留在本地。"""
from collections import Counter
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256 as digest
from pathlib import Path
import re
import unicodedata

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .financial_disclosure import HEADING, compact, read_statements
from .financial_filing_campaign import classify_title, date_evidence, pdf_bytes
from .financial_filing_subjects import signature
from .financial_publication_index import official_copies
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

# 两份在专题讨论中已按期间、报表标题及列角色核对的法定全文。
PORT = '001872.SZ'
PORT_REPORTS = (
    ('2019q3', '2019-10-31', '1207047468'),
    ('2020q3', '2020-10-31', '1208661798'),
)
FIELDS = ('parent_profit', 'net_profit', 'total_assets', 'parent_equity')


def printed_rows(doc, item, *, confirmed_basis):
    """只识别具名合并表、明确期间和人民币元的左右两列；期初余额从不作为比较期末。"""
    if not confirmed_basis:
        return []
    money = r'(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.[0-9]{2})'
    pair = re.compile(r'^(.*?)\s+'+money+r'\s+'+money+r'\s*$')
    labels = {'资产总计':'total_assets','归属于母公司所有者权益合计':'parent_equity',
              '归属于母公司股东权益合计':'parent_equity','净利润':'net_profit',
              '归属于母公司所有者的净利润':'parent_profit','归属于母公司股东的净利润':'parent_profit'}
    q = item['quarter']
    year = int(q[:4])
    surface = [(i+1,l.strip()) for i,p in enumerate(doc) for l in p.get_text(sort=True).splitlines() if l.strip()]
    hits = defaultdict(list)
    table = None
    for i,(page,line) in enumerate(surface):
        if re.match(r'^(?:法定代表人[:：]|(?:[一二三四五六七八九十、.0-9]+)?财务报表附注$)',compact(line)):
            table = None
        heading = HEADING.fullmatch(compact(line))
        if heading:
            table = None
            if heading[1]!='合并' or heading[2] not in ('资产负债表','利润表'):
                continue
            header_lines = []
            for _,v in surface[i+1:i+10]:
                if HEADING.fullmatch(compact(v)):
                    break
                header_lines.append(compact(v))
            header = ''.join(header_lines)
            if not re.search('单位:(?:人民币)?元(?![万千])',header):
                continue
            if heading[2]=='资产负债表':
                m = 3*int(q[-1])
                current = re.search(fr'{year}年0?{m}月{31 if m in (3,12) else 30}日',header)
                previous = re.search(fr'{year-1}年12月31日',header)
                if not current or not previous or current.start()>=previous.start():
                    continue
                table = 'balance'
            elif (q.endswith('4') and re.search(fr'{year}年度.*{year-1}年度',header)) or (
                '年初' in line and '报告期末' in line and '本期发生额上期发生额' in header):
                table = 'income'
            continue
        match = pair.fullmatch(unicodedata.normalize('NFKC',line))
        if not table or not match:
            continue
        name = re.sub(r'^(?:[一二三四五六七八九十\d]+[.、]|其中:)+','',compact(match[1]))
        name = re.sub(r'\((?:净亏损|亏损)以[“"]?[-−—][”"]?号填列\)$','',name)
        field = labels.get(name)
        if not field or (field in ('total_assets','parent_equity'))!=(table=='balance'):
            continue
        for side,amount in [('current',match[2]),('comparative',match[3])]:
            if side=='comparative' and table=='balance':
                continue
            period = q if side=='current' else str(year-1)+q[4:]
            hits[field,side].append(dict(field=field,report_period=period,column=side,pdf_page=page,
                amount_cny=str(Decimal(amount.replace(',',''))),original_unit='元',currency='CNY',
                scope='consolidated',accounting_standard='PRC_CAS',period_basis='instant' if table=='balance' else 'ytd'))
    return [v[0] for v in hits.values() if len(v)==1]


def collect(settings, targets):
    """targets 为按单一缺口影响排序后的有限公司报告期，重复运行重用不可变收据。"""
    if len(targets) > 12:
        raise ValueError('V5 preselected at most 12 ranked filings')
    reader = FrozenReader(settings)
    prior = reader.json(read(PROJECT_ROOT/'config/financial_release_v2.json')['core'])
    archive = reader.json(prior['dependencies']['evidence']['documents'])['files']
    root = settings.raw/'official_filings'/'ml_profit_v5'
    root.mkdir(parents=True, exist_ok=True)
    requests = Counter()
    items = []
    for symbol, part, day in targets:
        quarter = f'{part.year}q{(part.month+2)//3}'
        items.append((symbol, quarter, day.isoformat(), None))
    for quarter, day, number in PORT_REPORTS:
        items.append((PORT, quarter, day, f'https://static.cninfo.com.cn/finalpage/{day}/{number}.PDF'))
    entries = []
    with exclusive_file_lock(root/'acquire.lock'):
        for symbol, quarter, day, known_url in items:
            folder = root/symbol/(quarter+'_'+day)
            folder.mkdir(parents=True, exist_ok=True)
            receipt = folder/'receipt.json'
            if receipt.exists():
                entry = read(receipt)
                reader.file(entry['document'])
                entries.append(entry)
                continue
            item = {'symbol':symbol, 'quarter':quarter, 'announced_on':day, 'kind':'report'}
            peers = [v for v in archive if v['symbol']==symbol and v.get('quarter')==quarter
                     and v.get('announced_on')==day and v.get('kind') in ('report','corrected_report')]
            if len(peers)==1 and (not known_url or peers[0]['url']==known_url):
                doc = peers[0]
                ref = dict(path=doc['file'], sha256=doc['sha256'])
                reader.file(ref)
                entry = dict(**item,url=doc['url'],document=ref,received_at=doc.get('received_at'),
                             source='frozen_filing_inventory')
            else:
                if not known_url:
                    title = quarter[:4]+'年'+{'1':'第一季度报告','2':'半年度报告','3':'第三季度报告','4':'年度报告'}[quarter[-1]]
                    found = official_copies(symbol,[dict(item,title=title,announcement_id='target')],
                                            dict(disclosure_from=day,disclosure_to=day),folder,requests,classify_title,read)
                    matches = [v for p in folder.glob('*_periodic.json') for v in read(p)
                               if v['quarter']==quarter and v['announced_on']==day and v['kind'] in ('report','corrected_report')]
                    if len(matches)!=1 or 'target' not in found or matches[0]['kind']!='report':
                        entries.append(dict(item,status='no_unique_full_report'))
                        continue
                    known_url = found['target']['url']
                if not date_evidence(dict(item,url=known_url)):
                    raise ValueError('unconfirmed filing date')
                content, url = pdf_bytes(known_url, requests, folder)
                stamp = utc_now()
                checksum = digest(content).hexdigest()
                path = folder/(checksum+'.pdf')
                if not path.exists():
                    with path.open('xb') as dest:
                        dest.write(content)
                ref = file_reference(settings,path)
                if ref['sha256']!=checksum:
                    raise ValueError('filing bytes changed')
                entry = dict(**item,url=url,document=ref,received_at=stamp,source='official_full_report')
            json_new(receipt,entry)
            entries.append(entry)
        manifest = dict(documents=entries)
        dest = root/('documents-'+fingerprint(manifest)+'.json')
        if not dest.exists():
            json_new(dest,manifest | {'requests_this_build':dict(requests),'acquired_at':utc_now()})
    return file_reference(settings,dest)


def extract(settings, documents):
    """只从已确认发行人、合并范围、金额单位及实际报告期的印刷行产生候选凭据。"""
    import fitz

    reader = FrozenReader(settings)
    source = reader.json(documents)
    deps = dict(documents=documents,reader=sha256(Path(__file__)),
                statements=sha256(Path(__file__).with_name('financial_disclosure.py')),pymupdf=fitz.VersionBind)
    folder = settings.reports/'ml_profit_v5'/'filings'/fingerprint(deps)
    folder.mkdir(parents=True,exist_ok=True)
    out = folder/'cells.json'
    with exclusive_file_lock(folder/'extract.lock'):
        if out.is_file():
            return file_reference(settings,out)
        cells, inventory = [], []
        quarter_basis = {}
        for entry in source['documents']:
            if 'document' not in entry:
                inventory.append(entry)
                continue
            path = reader.file(entry['document'])
            item = dict(entry,sha256=entry['document']['sha256'])
            with fitz.open(path) as doc:
                names,codes = signature(doc)
                port = item['symbol']==PORT and any(item['url']==f'https://static.cninfo.com.cn/finalpage/{d}/{n}.PDF'
                        and item['announced_on']==d and item['quarter']==q for q,d,n in PORT_REPORTS)
                port = port and names==['招商局港口集团股份有限公司'] and (not codes or codes==[PORT[:6]])
                if item['symbol'][:6] not in codes and not port:
                    inventory.append(dict(symbol=item['symbol'],quarter=item['quarter'],status='issuer_code_unconfirmed'))
                    continue
                diagnostics = {}
                parsed = read_statements(doc,item,core_fields=FIELDS,diagnostics=diagnostics)
                text = ''.join(compact(p.get_text(sort=True)) for p in doc)
                cny = diagnostics['explicit_cny'] or bool(re.search(
                    r'(?:元、万元(?:、亿元)?指.{0,12}人民币元、人民币万元|本财务报表所采用的货币均为人民币)',text))
                basis = cny and diagnostics['explicit_cas'] and not diagnostics['alternative_basis']
                # 同一发行人次年季报沿用已在首份法定全文核对的境内编制基础；不反向支持首报。
                if port and quarter_basis.get(PORT) and item['quarter']=='2020q3' and not diagnostics['alternative_basis']:
                    basis = True
                if port and item['quarter']=='2019q3' and basis:
                    quarter_basis[PORT] = True
                precise = printed_rows(doc,item,confirmed_basis=basis)
                existing = {(x['report_period'],x['field'],x['column']):x for x in parsed
                            if x['scope']=='consolidated' and x['currency']=='CNY' and x['accounting_standard']=='PRC_CAS'}
                for x in precise:
                    key = (x['report_period'],x['field'],x['column'])
                    if key in existing and Decimal(str(existing[key]['amount_cny']))!=Decimal(x['amount_cny']):
                        raise ValueError('two extractions of the same filing disagree')
                    existing[key] = x
                parsed = list(existing.values())
                kept = 0
                for x in parsed:
                    if x['field'] not in FIELDS or x['scope']!='consolidated' or x['original_unit']!='元':
                        continue
                    if x['currency']!='CNY' or x['accounting_standard']!='PRC_CAS':
                        continue
                    if x['column']!='current' and (not port or x['field'] not in ('net_profit','parent_profit')):
                        continue
                    cells.append(dict(symbol=item['symbol'],part=x['report_period'],term=x['field'],day=item['announced_on'],
                                      value=x['amount_cny'],page=x['pdf_page'],column=x['column'],document=item['sha256'],
                                      url=item['url'],received_at=item['received_at'],basis=x['period_basis']))
                    kept += 1
                inventory.append(dict(symbol=item['symbol'],quarter=item['quarter'],document=item['sha256'],cells=kept))
        json_new(out,dict(dependencies=deps,rows=cells,inventory=inventory))
    return file_reference(settings,out)
