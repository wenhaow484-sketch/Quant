"""Document-bound issuer, dated closing/opening columns and conservative period adjudication."""
from decimal import Decimal
import re

from .financial_disclosure import compact, HEADING, VALUES, AMOUNT, read_statements, PREFIX, LABELS
from .financial_exploration import FIELDS
from .financial_filing_campaign import date_evidence
from .financial_filing_subjects import signature
from .financial_page_checks import SCALE

LEGAL = r'[\u4e00-\u9fffA-Za-z（）()·]{3,48}?(?:股份有限公司|集团有限公司)'
DATED = re.compile(r'(20\d\d)年0?(\d{1,2})月0?(\d{1,2})日?')


def issuer_proof(pdf, item, directory):
    names, codes = signature(pdf)
    if codes:
        return 'labelled_security_code' if codes == [item['symbol'][:6]] else None
    # 代码来自交易所按代码返回且已分页完成的目录；文件内封面全称须与具名编制主体逐字一致。
    if not directory or not date_evidence(item) or len(names) != 1:
        return None
    name = names[0]
    for page in pdf:
        if re.search(r'编制单位[:：]' + re.escape(name) + r'(?![\u4e00-\u9fff]{1,15}有限公司)',
                     compact(page.get_text(sort=True))):
            return 'exchange_issuer_and_exact_cover_preparer:' + name
    return None


def signed(text):
    return Decimal(text.replace(',', '').replace('(', '-').replace(')', ''))


def transition_tables(texts, unit_hint=None):
    """只认同一具名合并表内的年末/次年元旦、调整额及资产总计；遇母公司表即结束。"""
    rows = []
    flat = [(p, s) for p, page in enumerate(texts, 1) for s in page.splitlines() if s.strip()]
    for i, (p, line) in enumerate(flat):
        h = HEADING.fullmatch(compact(line))
        if not h or h.groups() != ('合并', '资产负债表'):
            continue
        before = compact(' '.join(s for _, s in flat[max(0, i-32):i]))
        if not re.search(r'(?:首次执行|新(?:租赁|收入|金融工具)准则|会计政策变更|年初财务报表)', before):
            continue
        section=[]
        for pg,s in flat[i+1:i+230]:
            if HEADING.fullmatch(compact(s)) or pg>p+4:
                break
            section.append((pg,s))
        # 日期有时拆至上下行；必须有明确年份、月日、调整列和连续日历关系。
        header=compact(' '.join(s for _,s in section[:12]))
        header=re.split('流动资产|货币资金|结算备付金|现金及存放',header)[0]
        dates=[(int(y),int(m),int(d)) for y,m,d in DATED.findall(header)]
        if len(dates)!=2 or not ('调整数' in header or '调整金额' in header or '调整影响' in header):
            continue
        a,b=dates
        if not (a[1:]==(12,31) and b==(a[0]+1,1,1)):
            continue
        # 调整列夹在两日期之间的表不能按“末、初、调整”读取。
        if header.find('调整', DATED.search(header).end()) < list(DATED.finditer(header))[1].end() and '调整' in header[:list(DATED.finditer(header))[1].start()]:
            continue
        u=re.search(r'单位[:：](?:人民币)?(百万元|万元|千元|元)',header)
        unit=u[1] if u else unit_hint
        if unit not in SCALE:
            continue
        for pg,s in section:
            m=VALUES.search(s)
            if not m or compact(s[:m.start()])!='资产总计':
                continue
            numbers=re.findall(AMOUNT,m[1])
            if len(numbers)<3:
                continue
            close,opening=map(signed,numbers[:2])
            # 部分表细分重分类及重计量，只有有符号调整额合计与两端勾稽才接受。
            if close==opening or abs(opening-close-signed(numbers[-1]))>Decimal('.02'):
                continue
            rows.append(dict(close=str(close*SCALE[unit]),opening=str(opening*SCALE[unit]),
                unit=unit,year=a[0],header_page=p,amount_page=pg,header=header[:350],
                policy_context=before[-500:],scope='consolidated',close_date=f'{a[0]}-12-31',opening_date=f'{b[0]}-01-01'))
    return rows


def instrument(title):
    t=compact(title)
    ancillary=re.search('申报稿|摘要|提示|核查|意见|英文|确认|保荐|董事会|决议|法律|附录|附表|关于|更正公告',t)
    if re.search(r'(?:招股说明书|上市公告书)(?:[（(][^)]*[)）])?$',t) and not ancillary:
        return 'formal_issuance'
    if t.endswith('招股意向书') and not ancillary:
        return 'published_prospectus_intent'
    if re.search(r'(?:审阅报告|审计报告及财务报表)$',t) and not ancillary:
        return 'financial_review_attachment'
    if '摘要' in t or '报告正文' in t:
        return 'summary'
    return None


def dated_cells(texts, item):
    """旧季度/跨页排版：只在完整表头内判列。元本身不证明人民币，期初也不证明上年末。"""
    period=item['quarter']
    y,q=int(period[:4]),int(period[-1])
    cover=compact(texts[0])
    named=f'{y}年'+('第一季度','半年度','第三季度','年度')[q-1] in cover
    flat=[(p,s) for p,page in enumerate(texts,1) for s in page.splitlines() if s.strip()]
    all_text=compact(' '.join(texts))
    reporting_cny=bool(re.search(r'(?:本(?:公司|集团|财务报表).{0,14}(?:记账本位币|列报货币).{0,8}人民币|'
        r'(?:以|采用)人民币(?:为|作为)(?:(?:本公司|本集团)(?:的)?)?记账本位币|'
        r'财务(?:报表|附注).{0,12}(?:金额|单位).{0,6}人民币元)',all_text))
    for i,(start,line) in enumerate(flat):
        h=HEADING.fullmatch(compact(line))
        if not h or h[1]!='合并' or h[2] not in ('资产负债表','利润表','现金流量表'):
            continue
        field={'资产负债表':'total_assets','利润表':'net_profit','现金流量表':'operating_cashflow'}[h[2]]
        section=[]
        for pg,s in flat[i+1:i+230]:
            if HEADING.fullmatch(compact(s)) or pg>start+5:
                break
            section.append((pg,s))
        head=compact(' '.join(s for _,s in section[:18]))
        head=re.split(r'流动资产|一[、.]|货币资金|现金及存放|销售商品|营业总收入',head)[0]
        u=re.search(r'单位[:：](?:人民币)?(百万元|万元|千元|元)',head)
        if not u or ('人民币' not in head and not reporting_cny) or re.search(r'币种:(?!人民币)',head) or re.search('调整数|调整金额',head):
            continue
        header_rows=' '.join(s for _,s in section[:14])
        if field=='total_assets':
            end=(y,3*q,(31,30,30,31)[q-1])
            ds=[tuple(map(int,t)) for t in DATED.findall(head)]
            if len(ds)>=2 and ds[-2]==end and ds[-1] in ((y-1,12,31),(y,1,1)):
                cols=[(0,period,'current',str(end))]
                if ds[-1]==(y-1,12,31):
                    cols.append((1,f'{y-1}q4','comparative',str(ds[-1])))
            elif named and re.search('项目.*期末余额.*(?:期初|年初)余额',head):
                cols=[(0,period,'current','named reporting period-end')]
            else:
                continue
        else:
            roles=re.findall('本期发生额|上期发生额|本期金额|上期金额',head)
            pair=roles in (['本期发生额','上期发生额'],['本期金额','上期金额'])
            explicit_span=re.search(fr'{y}年(?:0?1月0?1日|0?1)[—–~至到-]0?{3*q}月',head)
            years=re.findall(r'(20\d\d)年(?:前三季度|半年度|度|1[-—至]9月)',head)
            if '7-9月' in head or '7—9月' in head:
                continue
            if (pair and (explicit_span or named and q in (1,2,4) or '年初至报告期末' in compact(line))
                    or years[-2:]==[str(y),str(y-1)]):
                cols=[(0,period,'current',f'{y}-01 to {3*q:02}'),(1,f'{y-1}q{q}','comparative',f'{y-1}-01 to {3*q:02}')]
            else:
                continue
        for j,(pg,s) in enumerate(section):
            m=VALUES.search(s)
            if not m:
                continue
            label=PREFIX.sub('',compact(s[:m.start()]) or (compact(section[j-1][1]) if j else ''))
            if not re.fullmatch('(?:'+LABELS[field]+r')(?:\((?:亏损|净亏损).*|注释\d+)?',label):
                continue
            nums=re.findall(AMOUNT,m[1])
            if len(nums)==3 and '附注' in header_rows and re.fullmatch(r'\d{1,2}',nums[0]):
                nums=nums[1:]
            if len(nums)!=2:
                continue
            for ix,per,col,date_label in cols:
                yield dict(stock_code=item['symbol'],report_period=per,field=field,column=col,
                    amount_cny=float(signed(nums[ix])*SCALE[u[1]]),currency='CNY',currency_confirmation='explicit',
                    scope='consolidated',period_basis='instant' if field=='total_assets' else 'ytd',original_unit=u[1],
                    pdf_page=pg,header_page=start,header=head,column_date=date_label,document_sha256=item['sha256'],
                    disclosure_date=item['announced_on'],source_url=item['url'],accounting_standard='unspecified')


def new_documents(settings, docs, entries):
    import fitz
    from .lake import sha256
    from .config import within_root
    directory={(d['symbol'],d['announced_on'],d['announcement_id']) for d in entries}
    full={(d['item']['symbol'],d['item']['announced_on'],d['item']['quarter'],d['item']['kind'])
          for d in docs if d['status']=='read' and d['item']['kind'] in ('report','corrected_report')
          and instrument(d['item']['title'])!='summary' and d['facts']}
    out=[]; moves=[]
    for d in docs:
        item=d['item']
        if (instrument(item['title'])=='summary' and
                (item['symbol'],item['announced_on'],item['quarter'],item['kind']) in full):
            moves.append(dict(title=item['title'],reason='summary_paired_with_full_report',id=item['announcement_id']))
            continue
        if d['status'] not in ('issuer_unconfirmed','read') or not item.get('file'):
            out.append(d); continue
        path=within_root(settings.warehouse,item['file'])
        if sha256(path)!=item['sha256']:
            raise ValueError('issuer PDF digest mismatch')
        key=(item['symbol'],item['announced_on'],item['announcement_id'])
        with fitz.open(path) as pdf:
            proof='v1_labelled_security_code' if d['status']=='read' else issuer_proof(pdf,item,key in directory)
            if not proof:
                out.append(d); continue
            diag=d.get('diagnostics',{}).copy()
            facts=d['facts'] if d['status']=='read' else read_statements(pdf,item,core_fields=FIELDS,diagnostics=diag)
            extra={}
            for f in dated_cells([p.get_text(sort=True) for p in pdf],item):
                extra.setdefault((f['report_period'],f['field']),[]).append(f)
            known={(f['report_period'],f['field']):f for f in facts}
            for k,items in extra.items():
                if len(items)!=1:
                    continue
                other=known.get(k)
                if other and other['amount_cny']!=items[0]['amount_cny']:
                    known[k]=other | dict(evidence_issue='two_dated_tables_disagree')
                elif not other or other.get('currency_confirmation')!='explicit':
                    known[k]=items[0]
            facts=list(known.values())
        out.append(d | dict(status='read',facts=facts,diagnostics=diag,issuer_proof=proof))
        if d['status']!='read':
            moves.append(dict(title=item['title'],reason='exact_issuer_recovered',proof=proof))
    return out,moves

