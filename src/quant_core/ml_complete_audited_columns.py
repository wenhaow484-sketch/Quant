"""Read explicitly dated consolidated columns from the positioned text of regular reports."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re

from .financial_disclosure import compact, HEADING, LABELS, PREFIX, TABLE
from .ml_complete_field_repairs import TERMS
from .ml_complete_print import SCALE


DATE = re.compile(r'(20\d{2})年(\d{1,2})月(\d{1,2})日')
AUDIT = re.compile(r'\((?:未经审计|经审计|已审计)\)$')
UNIT = re.compile(r'(?:金额)?单位(?:[:：]|为|均为)?人民币(百万元|万元|千元|元)')
NUMBER = re.compile(r'(?:-?\d{1,3}(?:,\d{3})+|-?\d+)(?:\.\d+)?')
BLOCK = re.compile(r'^(?:(?:[一二三四五六七八九十\d().、]+)?(?:合并及母公司|合并和母公司|母公司|本公司|公司|本行).{0,8}(?:资产负债表|利润表|现金流量表)|(?:合并|母公司)?财务报表附注|附注[:：])')
LABEL = {term:re.compile('(?:'+LABELS[field]+r')(?:\((?:净亏损|亏损|损失)[^()]*\))?')
         for term,(_,field) in TERMS.items() if term!='ordinary_book'}


def _layout(page):
    """Use native lines for captions and individual words for amounts with shared spans."""
    lines = []
    for block in page.get_text('dict',flags=0)['blocks']:
        for line in block.get('lines',[]):
            if abs(line.get('dir',(1,0))[1])>.1:
                continue
            raw = compact(''.join(s['text'] for s in line['spans']))
            if raw:
                x,y,right,bottom = line['bbox']
                lines.append((x,(y+bottom)/2,right,raw))
    words = [(x,(y+bottom)/2,right,compact(token))
             for x,y,right,bottom,token,*_ in page.get_text('words')]
    return lines,words


def _role(text,table,end):
    text = AUDIT.sub('',text)
    if table=='balance':
        if text in ('期末余额','年末余额'):
            return 'current'
        if text in ('期初余额','年初余额'):
            return 'opening'
        if end.month==12 and text in ('上期期末余额','上年年末余额','上年末余额'):
            return 'comparative'
        parsed = DATE.fullmatch(text)
        if parsed:
            y,m,d = map(int,parsed.groups())
            if (y,m,d)==(end.year,end.month,end.day):
                return 'current'
            if (y,m,d)==(end.year-1,12,31):
                return 'comparative'
            if (y,m,d)==(end.year,1,1):
                return 'opening'
    else:
        if text in ('本期金额','本期发生额','本期数','本年累计'):
            return 'current'
        if text in ('上期金额','上期发生额','上年同期数','上年同期累计','上年同期金额'):
            return 'comparative'
    return None


def _header(lines,heading_y,table,end):
    near = [(x,y,r,t) for x,y,r,t in lines if heading_y<y<=heading_y+120]
    roles = [(x,y,r,role) for x,y,r,t in near if (role:=_role(t,table,end))]
    candidates = []
    for _,y,_,_ in roles:
        paired = sorted((x,cy,r,role) for x,cy,r,role in roles if abs(cy-y)<=4)
        names = [v[3] for v in paired]
        if sorted(names) not in (['comparative','current'],['comparative','current','opening']):
            continue
        if any(first[2]>=second[0] for first,second in zip(paired,paired[1:])):
            continue
        prefix = [t for _,cy,_,t in near if cy<=y+3]
        units = {m[1] for t in prefix for m in UNIT.finditer(t)}
        if len(units)!=1 or any(re.search(r'调整|重述|变更前|变更后|母公司|本公司|本集团|外币|港元|美元',t) for t in prefix):
            continue
        # Any additional annotated column could change the role of an aligned number.
        if any(abs(cy-y)<=4 and x>=paired[0][0]-2 and _role(t,table,end) is None
               for x,cy,_,t in near):
            continue
        if table=='balance' and any(t in ('期末余额','年末余额') for t in prefix):
            if not any(t==f'{end.year}年{end.month}月{end.day}日' for t in prefix):
                continue
        if any(t in ('上期期末余额','上年年末余额','上年末余额') for t in prefix) and len(paired)!=3:
            continue
        if table!='balance':
            # 本期金额 by itself can describe a single quarter in a third-quarter report.
            explicit = {3:'第一季度',6:'半年度',9:'前三季度',12:'度'}[end.month]
            if not any(t==f'{end.year}年{explicit}' or re.fullmatch(
                fr'{end.year}年0?1[-至到—–]0?{end.month}月',t) for t in prefix):
                continue
            if any(re.search(r'第[二三四]季度|年(?:[47]|10)[-至到—–]',t) for t in prefix):
                continue
        candidates.append((max(v[1] for v in paired),tuple(((x+r)/2,role) for x,_,r,role in paired),units.pop()))
    distinct = set(candidates)
    return distinct.pop() if len(distinct)==1 else None


def _number(token):
    if token.startswith('(') and token.endswith(')'):
        core = token[1:-1]
        return -Decimal(core.replace(',','')) if NUMBER.fullmatch(core) and not core.startswith('-') else None
    return Decimal(token.replace(',','')) if NUMBER.fullmatch(token) else None


def _row(words,right,y,columns):
    values = sorted((x,cy,r,value) for x,cy,r,t in words if x>right and abs(cy-y)<=6
                    and (value:=_number(t)) is not None)
    if len(values)!=len(columns):
        return None
    if max(v[1] for v in values)-min(v[1] for v in values)>3:
        return None
    centers = [p[0] for p in columns]
    if len({min(range(len(centers)),key=lambda i:abs((x+r)/2-centers[i])) for x,_,r,_ in values})!=len(centers):
        return None
    for idx,(x,cy,r,v) in enumerate(values):
        gap = min(abs(centers[idx]-other) for j,other in enumerate(centers) if idx!=j)
        if abs((x+r)/2-centers[idx])>gap*.48:
            return None
        # A single isolated digit just below the right edge can complete clipped cents.
        if any(0<ny-cy<=15 and abs(nr-r)<8 and re.fullmatch(r'\d',t) for _,ny,nr,t in words):
            return None
    return [v for _,_,_,v in values]


def audited_statement_cells(doc,end,*,basis,pages=None,allow_revenue=False):
    """Read regular-report pages after the caller verifies issuer, date and accounting basis.

    Page numbers are one-based. Each new page needs an explicit group heading. A
    continuation may inherit columns only from the preceding page of the same
    group statement. Ordinary revenue additionally requires the caller's scope check.
    """
    if not basis or not isinstance(end,date) or (end.month,end.day) not in ((3,31),(6,30),(9,30),(12,31)):
        return []
    found = defaultdict(list)
    previous = None
    for n in sorted(set(range(1,len(doc)+1) if pages is None else pages)):
        if not 1<=n<=len(doc):
            continue
        page = doc[n-1]
        body = compact(page.get_text())
        if not any('合并'+name in body for name in TABLE):
            previous = None
            continue
        lines,words = _layout(page)
        heads = sorted((y,t) for _,y,_,t in lines if HEADING.fullmatch(t) or BLOCK.match(t))
        for i,(hy,title) in enumerate(heads):
            match = HEADING.fullmatch(title)
            table = TABLE.get(match[2]) if match and match[1]=='合并' else None
            if not table:
                previous = None
                continue
            end_y = heads[i+1][0] if i+1<len(heads) else float('inf')
            segment = [(x,y,r,t) for x,y,r,t in lines if hy<y<end_y]
            header = _header(segment,hy,table,end)
            if not header and title.endswith('(续)') and previous and previous[:2]==(n-1,table):
                # An unrecognized new header, unit or adjustment cannot inherit an old layout.
                pre = [t for _,y,_,t in segment if y<hy+95]
                if not any(re.search(r'单位|\d{4}年|期初|期末|本期|上期|调整|重述',t) for t in pre):
                    header = hy,previous[2],previous[3]
            previous = None
            if not header:
                continue
            header_y,columns,unit = header
            previous = n,table,columns,unit
            for _,y,right,text in segment:
                if y<=header_y:
                    continue
                label = PREFIX.sub('',text)
                for term,matcher in LABEL.items():
                    if TERMS[term][0]!=table or (term=='revenue' and not allow_revenue) or not matcher.fullmatch(label):
                        continue
                    # A lone 净利润 may be a line-wrapped caption for parent or minority profit.
                    if term=='profit' and label.startswith('净利润') and any(0<y-ly<=21 and lx<right
                        and re.search(r'归属(?:于)?(?:母公司|上市公司股东|少数股东).*',t)
                        for lx,ly,_,t in segment):
                        continue
                    values = _row(words,right,y,columns)
                    if values is None:
                        continue
                    for (_,role),value in zip(columns,values):
                        if role=='opening':
                            continue
                        part = (end if role=='current' else date(end.year-1,12,31) if table=='balance'
                                else end.replace(year=end.year-1))
                        row=dict(part=str(part),term=term,amt=str(value*SCALE[unit]),
                            unit=unit,page=n,side=role,carrier_period=str(end),scope='consolidated',
                            period_basis='instant' if table=='balance' else 'ytd',basis=basis+'|audited_columns')
                        if table=='balance' and len(columns)==3 and role=='comparative':
                            by_role={r:(idx,str(values[idx-1]*SCALE[unit])) for idx,(_,r) in enumerate(columns,1)}
                            row.update(opening_cny=by_role['opening'][1],opening_col=by_role['opening'][0],
                                       previous_close_col=by_role['comparative'][0])
                            # The existing filing witness includes 'basis' verbatim. The PDF
                            # hash and page are prefixed by its writer. Column indexes are 1-based.
                            row['basis']+=(f"|opening_cny={row['opening_cny']}|opening_col={row['opening_col']}"
                                           f"|previous_close_col={row['previous_close_col']}")
                        found[part,term].append(row)
    return [rows[0] for rows in found.values()
            if len({(Decimal(row['amt']), row.get('opening_cny'), row.get('opening_col'), row.get('previous_close_col'))
                    for row in rows})==1]
