"""Date- and column-specific evidence from offering annexes and corrected financial statements."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re

from .financial_disclosure import compact, HEADING, TABLE, PREFIX, VALUES, LABELS

UNIT=re.compile(r'(?:单位[:：]?(?:人民币)?|人民币)(百万元|万元|千元|元)')
SCALE={'元':1,'万元':10000,'千元':1000,'百万元':1000000}
FIELDS={'balance':('total_assets','parent_equity','total_liabilities'),'income':('net_profit','parent_profit','revenue'),
        'cashflow':('operating_cashflow',)}
YTD=re.compile(r'(20\d{2})\s*年\s*(?:度|(?:0?1\s*月\s*0?1\s*日\s*[—–－至到~-]\s*)?0?1\s*[—–－至到~-]\s*(3|6|9|12)\s*月|前三季度|半年度)')
INSTANT=re.compile(r'(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
NUMERIC_DATE=re.compile(r'(?<![\d.])(20\d{2})[./-](\d{1,2})[./-](\d{1,2})(?![\d.])')
END_MONTH={3:31,6:30,9:30,12:31}
AMOUNT=re.compile(r'-?\d[\d,]*(?:\.\d+)?|\(-?\d[\d,]*(?:\.\d+)?\)')
EQUITY_LABELS={'股本':1,'实收资本':1,'实收资本(或股本)':1,'资本公积':1,'盈余公积':1,'未分配利润':1,
    '减:库存股':-1,'其他综合收益':1,'专项储备':1,'一般风险准备':1,'外币报表折算差额':1,'交易风险准备':1}
NONCOMMON={'其他权益工具','其中:优先股','优先股','永续债','其他权益工具合计'}


def row_labels(section,index,prefix):
    """Recover wrapped labels only by exact matching within the same row and printed page."""
    pg=section[index][0]
    label=compact(prefix)
    before=compact(section[index-1][1]) if index and section[index-1][0]==pg else ''
    after=compact(section[index+1][1]) if index+1<len(section) and section[index+1][0]==pg else ''
    if len(before)>38 or re.search(r'\d[\d,]*\.\d\d',before):before=''
    if len(after)>22 or re.search(r'\d[\d,]*\.\d\d',after):after=''
    return {PREFIX.sub('',value) for value in (label,before+label,label+after,before+label+after) if value}


def book_from_columns(section,columns,parents,unit):
    """Reconcile every displayed line from the equity heading to the parent subtotal."""
    start=[i for i,(_,s) in enumerate(section) if compact(s).rstrip(':') in ('所有者权益','股东权益','所有者权益(或股东权益)')]
    if len(start)!=1:return []
    children={};tool=None;end=None
    for i in range(start[0]+1,len(section)):
        _,line=section[i]; label=compact(line)
        if label.startswith(('归属于母公司所有者权益','归属于母公司股东权益')):
            end=i;break
        m=VALUES.search(line)
        if m is None:
            if label in EQUITY_LABELS or label in NONCOMMON:continue
            # Wrapped amounts or incomplete/unrecognised sub-lines cannot establish ordinary equity.
            return []
        name=compact(line[:m.start()]);numbers=AMOUNT.findall(m[1])
        if len(numbers)!=len(columns) or name not in EQUITY_LABELS and name not in NONCOMMON:return []
        amounts=[Decimal(z.replace(',','').replace('(','-').replace(')',''))*SCALE[unit] for z in numbers]
        if name in ('其他权益工具','其他权益工具合计'):
            if tool is not None:return []
            tool=amounts
        elif name in NONCOMMON:
            if any(amounts) and tool is None:return []
        elif name in children:return []
        else:children[name]=amounts
    if end is None or not ({'股本','实收资本','实收资本(或股本)'} & children.keys()) or not {'资本公积','未分配利润'}<=children.keys():
        return []
    out=[]
    for i,p in enumerate(columns):
        row=parents.get(p)
        if row is None or row['unit']!=unit:continue
        ordinary=sum(amounts[i]*EQUITY_LABELS[label] for label,amounts in children.items())
        tools=tool[i] if tool is not None else Decimal(0)
        if tools>=0 and ordinary+tools==Decimal(row['amt']):
            out.append(dict(row,term='ordinary_book',amt=str(ordinary),basis='printed_equity_components'))
    return out


def period_columns(lines,table):
    """Use the ordered header cells on the printed table. Only calendar YTD/close periods qualify."""
    options=set()
    for line in lines:
        if any(x in line for x in ('调整前','调整后','期初','变更前','变更后','母公司财务报表')):
            return ()
        if table=='balance':
            raw=INSTANT.findall(line) or NUMERIC_DATE.findall(line)
            if len(raw)<2:continue
            if any(END_MONTH.get(int(m))!=int(d) for _,m,d in raw):continue
            days=tuple(date(int(y),int(m),int(d)) for y,m,d in raw)
        else:
            matches=list(YTD.finditer(line))
            if len(matches)<2:continue
            days=[]
            for m in matches:
                label=m[0];end=int(m[2]) if m[2] else 9 if '前三季' in label else 6 if '半年' in label else 12
                days.append(date(int(m[1]),end,END_MONTH[end]))
            days=tuple(days)
        if len(set(days))==len(days): options.add(days)
    return next(iter(options)) if len(options)==1 else ()


def multi_period_cells(doc,field_term):
    """IPO/correction annexes must identify each column, consolidated scope, currency and units."""
    plains=[p.get_text() for p in doc]
    sample=''.join(compact(p) for p in plains)
    cas=bool(re.search('(?:按照|根据|执行|遵循).{0,18}企业会计准则',sample))
    cny=bool(re.search('记账本位币.{0,12}人民币|人民币.{0,10}记账本位币|本位币为人民币|'
        '元[、/,]万元(?:[、/,]亿元)?(?:指|系指|分别指)人民币元[、/,](?:人民币)?万元',sample))
    if not cas or re.search('本(?:公司|集团|合并)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',sample):
        return []
    found=defaultdict(list)
    for pg,body in enumerate(plains):
        if not any('合并'+table in compact(body) for table in TABLE):continue
        lines=[(i+1,l) for i in range(pg,min(pg+4,len(plains))) for l in doc[i].get_text(sort=True).splitlines() if l.strip()]
        for j,(number,line) in enumerate(lines):
            if number!=pg+1:break
            head=HEADING.fullmatch(compact(line))
            if not head or head[1]!='合并' or head[2] not in TABLE:continue
            table=TABLE[head[2]]
            end=next((i for i in range(j+1,len(lines)) if HEADING.fullmatch(compact(lines[i][1]))),len(lines))
            section=lines[j+1:end]; header=[t for _,t in section[:12]]
            cols=period_columns(header,table)
            um=UNIT.search(compact(' '.join(header)))
            if not cols or not um or not (cny or '人民币' in ''.join(header)):continue
            unit=um[1]
            section_parents={}
            for row_index,(location,line) in enumerate(section):
                # Values are right-aligned. Require all columns to avoid shifting a blank amount.
                match=re.search(r'(?<!\S)([(-]?\d[\d,.()\s—–-]*)\s*$',line)
                if not match:continue
                nums=AMOUNT.findall(match[1])
                if len(nums)!=len(cols):continue
                labels=row_labels(section,row_index,line[:match.start()])
                hits=[field for field in FIELDS[table] if any(re.fullmatch('(?:'+LABELS[field]
                    +r')(?:\((?:亏损|净亏损|损失|亏损总额)[^()]{0,35}\))?',label) for label in labels)]
                if len(hits)==1:
                    field=hits[0]
                    for part,token in zip(cols,nums):
                        v=Decimal(token.replace(',','').replace('(','-').replace(')',''))*SCALE[unit]
                        item=dict(part=str(part),term=field_term[field],amt=str(v),unit=unit,
                            page=location,header_page=pg+1,side='dated_annex',carrier_period=str(max(cols)),
                            scope='consolidated',period_basis='instant' if table=='balance' else 'ytd',
                            basis='explicit_cas_currency')
                        found[part,field].append(item)
                        if field=='parent_equity':section_parents[part]=item
            if table=='balance' and section_parents:
                for row in book_from_columns(section,cols,section_parents,unit):
                    found[date.fromisoformat(row['part']),'ordinary_book'].append(row)
    return [rows[0] for rows in found.values() if len({x['amt'] for x in rows})==1]


def correction_cells(doc, field_term):
    """Only the signed after-column of an explicitly dated consolidated correction table."""
    rows = defaultdict(list)
    period = table = unit = None
    header = False
    for pg,page in enumerate(doc,1):
        for raw in page.get_text(sort=True).splitlines():
            line = compact(raw)
            period_match = re.search(r'对(20\d{2})年(度|半年度|第[一三]季度)(?:报告)?合并财务报表',line)
            if period_match:
                year, kind = period_match.groups()
                month = {'度':12,'半年度':6,'第一季度':3,'第三季度':9}[kind]
                # A third-quarter adjustment table without a YTD heading can be single-quarter.
                period = date(int(year),month,END_MONTH[month])
                table = unit = None
                header = False
                continue
            if '母公司财务报表' in line or '母公司资产负债表' in line or '母公司利润表' in line:
                period = None
            heading = HEADING.fullmatch(line)
            if heading:
                table = TABLE.get(heading[2]) if heading[1]=='合并' else None
                unit, header = None, False
                continue
            if not period or not table:
                continue
            if re.match(r'^[一二三四五六七八九十]+、',line):
                table,header = None,False
                continue
            match = UNIT.search(line)
            if match:
                unit = match[1]
            if re.search(r'调整前(?:金额)?调整(?:金额|数)调整后(?:金额)?',line):
                header = True
                continue
            if not header or not unit or (table!='balance' and period.month==9):
                continue
            match = VALUES.search(raw)
            if not match:
                continue
            tokens = AMOUNT.findall(match[1])
            if len(tokens)!=3:
                continue
            label = PREFIX.sub('',compact(raw[:match.start()]))
            for field in FIELDS[table]:
                if not re.fullmatch('(?:'+LABELS[field]+')',label):
                    continue
                before,change,after = (Decimal(v.replace(',','').replace('(','-').replace(')',''))*SCALE[unit] for v in tokens)
                if before+change!=after:
                    continue
                rows[period,field].append(dict(part=str(period),term=field_term[field],amt=str(after),
                    before=str(before),page=pg,unit=unit,side='correction_after',carrier_period=str(period),
                    scope='consolidated',period_basis='instant' if table=='balance' else 'ytd',basis='signed_correction'))
    return [v[0] for v in rows.values() if len({x['amt'] for x in v})==1]
