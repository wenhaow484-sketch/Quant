"""Check the physical scope and header of regular-report cells against the original PDF.

The first-pass parser can join an unrelated vertical page label to a statement title,
or read two staggered year labels in the opposite order to their financial columns.
The independent check below reads the positioned text only on nearby statement pages.
"""
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from .financial_disclosure import compact, HEADING, LABELS, PREFIX, TABLE
from .ml_complete_print import SCALE


TERMS = {
    'assets': ('balance', 'total_assets'), 'liabilities': ('balance', 'total_liabilities'),
    'parent_equity': ('balance', 'parent_equity'), 'ordinary_book': ('balance', 'parent_equity'),
    'profit': ('income', 'net_profit'), 'parent_profit': ('income', 'parent_profit'),
    'revenue': ('income', 'revenue'), 'ocf': ('cashflow', 'operating_cashflow'),
}
AMOUNT = re.compile(r'(?:-?\d[\d,]*(?:\.\d+)?|\(\d[\d,]*(?:\.\d+)?\))')
DATE = re.compile(r'(20\d\d)(?:年|[-./])(\d{1,2})(?:月|[-./])(\d{1,2})日?')
FLOW_DATE = re.compile(r'(20\d\d)年(度|半年度|前三季度|第一季度|1(?:月1日)?[-至到—–~](3|6|9|12)月(?:\d\d日)?)')
COMBINED = re.compile(r'(?:[\d、().]+)?合并(?:及|和)母公司(资产负债表|利润表|现金流量表)(?:\(续\))?')
SIGNS = {
    'current': {'本期发生额', '本期金额', '本期数', '本年累计', '本年金额', '期末余额'},
    'comparative': {'上期发生额', '上期金额', '上期数', '上年同期数', '上年同期金额', '上年同期累计','上年金额'},
}


def _layout(page):
    # Native lines preserve the table cell that vertical watermarks pollute in sorted text.
    positions = []
    words = None
    for block in page.get_text('dict', flags=0).get('blocks', []):
        for line in block.get('lines', []):
            if abs(line.get('dir', (1, 0))[1]) > .1:
                continue
            box = line['bbox']
            raw = ''.join(span['text'] for span in line['spans'])
            value = compact(raw)
            tokens = raw.split()
            if len(tokens) in (2,4) and all(AMOUNT.fullmatch(t) and '.' in t for t in tokens):
                # Some typesetters put both table values in one PDF text span.
                # Keep actual word bounding boxes; splitting the string in half
                # would lose the position of columns with different digit counts.
                if words is None:
                    words = page.get_text('words')
                matches = sorted((x0,y0,x1,y1,t) for x0,y0,x1,y1,t,*_ in words if
                                 box[0]-.5<=x0<x1<=box[2]+.5 and box[1]-.5<=y0<y1<=box[3]+.5)
                if [v[-1] for v in matches]==tokens:
                    positions.extend((x0,(y0+y1)/2,x1,t) for x0,y0,x1,y1,t in matches)
                    continue
            if value:
                positions.append((box[0], (box[1]+box[3])/2, box[2], value))
    return positions


def _heading(text):
    matched = HEADING.fullmatch(text)
    if matched:
        return matched[1], TABLE.get(matched[2])
    matched = COMBINED.fullmatch(text)
    if matched:
        return 'combined', TABLE[matched[1]]
    return None


def _date_role(label, table, end):
    label = label.replace('(已重述)', '').replace('(经重述)', '')
    if table=='balance' and label in ('期初余额','年初余额'):
        return 'opening'
    if label in SIGNS['current']:
        return 'current'
    if label in SIGNS['comparative']:
        return 'comparative'
    if table == 'balance':
        parsed = DATE.fullmatch(label)
        if not parsed:
            return None
        try:
            when = date(*(int(number) for number in parsed.groups()))
        except ValueError:
            return None
        if when == end:
            return 'current'
        if when == date(end.year-1, 12, 31):
            return 'comparative'
        if when == date(end.year, 1, 1):
            return 'opening'
    else:
        parsed = FLOW_DATE.fullmatch(label)
        if not parsed:
            return None
        year, period, months = parsed.groups()
        month = int(months) if months else {'度':12, '半年度':6, '前三季度':9, '第一季度':3}[period]
        if month == end.month and int(year) in (end.year, end.year-1):
            return 'current' if int(year)==end.year else 'comparative'
    return None


def _number(token, scale):
    if AMOUNT.fullmatch(token):
        try:
            return Decimal(token.replace(',', '').replace('(', '-').replace(')', ''))*scale
        except InvalidOperation:
            pass
    return None


def _wrapped_cents(places, left, y, right):
    """A digit on its own immediately underneath may continue an amount in the cell."""
    short_cent = any(x==left and ny==y and r==right and re.search(r'\.\d$',token)
                     for x,ny,r,token in places)
    return short_cent and any(0<ny-y<=17 and x>=left and abs(r-right)<=8 and re.fullmatch(r'\d',token)
                              for x,ny,r,token in places)


def _row_labels(places, field, term):
    target = re.compile('(?:'+LABELS[field]+r')(?:\((?:亏损|净亏损|损失).*|注释\d+|[七六五]、?\d+)?')
    for left,ly,right,txt in places:
        if _number(txt,1) is not None:
            continue
        stripped = PREFIX.sub('',txt)
        if term=='profit' and any(0<ly-y<=20 and x<right and
                re.search(r'归属(?:于)?(?:母公司|上市公司股东|少数股东).*(?:的|所有者)$',prefix)
                for x,y,_,prefix in places):
            continue
        if target.fullmatch(stripped):
            yield right,ly
        # An unnumbered second line can complete the subject or its printed loss
        # qualifier. Require overlapping label-column x ranges and adjacent lines.
        following = [(y,x2,t) for x,y,x2,t in places if 0<y-ly<=20 and x<right and
                     (x2>left or left-40<=x<=left and len(t)<=4)
                     and _number(t,1) is None]
        if not following:
            continue
        next_y = min(y for y,_,_ in following)
        for y,x2,suffix in following:
            if y==next_y and (not target.fullmatch(stripped) or suffix.startswith('(')):
                if target.fullmatch(stripped+suffix):
                    yield max(right,x2),(ly+y)/2


def _header_roles(layouts, p, hy, page, amount_y, table, end):
    """A header may continue on the next page. Stop before any data row in this table."""
    pairs=[]
    for hp in range(p,min(p+1,page)+1):
        data=layouts[hp]
        if hp>p:
            crossed=[txt for _,y,_,txt in layouts[p] if y>hy and _number(txt,1) is not None
                     and (',' in txt or '.' in txt)]
            if crossed:
                break
        headers=[(x,y,x2,role) for x,y,x2,txt in data
                 if (p,hy)<(hp,y)<(page,amount_y) and (y-hy<165 if hp==p else y<205)
                 and (role:=_date_role(txt,table,end))]
        for x1,y1,r1,role1 in headers:
            for x2,y2,_,role2 in headers:
                if x2<=r1 or abs(y1-y2)>14 or {role1,role2} not in (
                        {'current','comparative'}, {'current','opening'}):
                    continue
                if hp!=p and not any(txt=='项目' and x<x1 and abs(y-min(y1,y2))<=14
                                     for x,y,_,txt in data):
                    continue
                pairs.append((hp,max(y1,y2),role1,role2))
        if pairs:
            break
    if not pairs:
        return set()
    first_page,earliest=min((n,y) for n,y,_,_ in pairs)
    return {(s1,s2) for n,y,s1,s2 in pairs if n==first_page and y<=earliest+2}


def _check_cell(cell, end, layouts):
    term = cell['term']
    table, field = TERMS[term]
    page = cell['page']
    places = layouts[page]
    scale = SCALE[cell['unit']]
    amount = Decimal(str(cell['amt']))
    printed = [(x,y,right,val) for x,y,right,raw in places if (val:=_number(raw,scale)) is not None]
    records = set()
    for right, ly in _row_labels(places,field,term):
        # A two-line caption vertically centres the number between the first and second lines.
        values = [(x,y,x2,v) for x,y,x2,v in printed if x>right and abs(y-ly)<=8]
        for _,y,_,_ in values:
            row = sorted({(x,x2,v) for x,ny,x2,v in values if abs(ny-y)<2.5})
            if len(row) not in (2,4):
                continue
            heads = [(p,hy,scope,tab) for p,data in layouts.items() if p<=page
                     for _,hy,_,txt in data if (p,hy)<(page,y) and (h:=_heading(txt))
                     for scope,tab in [h]]
            if not heads:
                continue
            p, hy, scope, tab = max(heads,key=lambda h:(h[0],h[1]))
            if scope != '合并' or tab != table:
                records.add(('reject','parent_or_other_statement'))
                continue
            # Bind the period cells on the heading page to physical x positions. The first
            # valid pair is the statement header; a subsequent amount can never be a year label.
            sorted_roles = _header_roles(layouts,p,hy,page,y,table,end)
            if len(sorted_roles)!=1 or len(row)!=2:
                continue
            roles, = sorted_roles
            side = cell['side']
            if side not in roles:
                records.add(('reject','opening_is_not_previous_close'))
                continue
            idx = roles.index(side)
            value = row[idx][2]
            if _wrapped_cents(places,row[idx][0],y,row[idx][1]):
                records.add(('reject','amount_continues_on_next_line'))
                continue
            if term=='ordinary_book':
                # In this parser regular-report ordinary book is parent equity minus the
                # explicitly printed nonordinary instruments in the same balance table.
                tools = set()
                for _,ty,rr,name in places:
                    if name not in ('其他权益工具','其他权益工具合计') or not (p,hy)<(page,ty)<(page,y):
                        continue
                    nums=sorted((x,v) for x,ny,_,v in printed if abs(ny-ty)<3 and x>rr)
                    if len(nums)==2:
                        tools.add(nums[idx][1])
                if len(tools)!=1:
                    continue
                tool,=tools
                if tool<0:
                    continue
                value-=tool
            records.add(('value',value))
    if records == {('value',amount)}:
        return None, amount
    if len(records)==1:
        tag,value = next(iter(records))
        if tag=='value':
            return 'amount_does_not_match_physical_column',value
        if tag=='reject':
            return value,None
    return 'physical_header_scope_or_row_unresolved',None


def verify_printed_cells(doc, cells, end, *, repair_swapped_columns=False):
    """Verify regular-report current/comparative candidates, retaining annex-specific routes.

    Returns (accepted, rejected). Rejected rows include a reason and preserve all input
    provenance. The routine intentionally leaves ambiguous geometry unresolved.
    """
    accepted, rejected = [], []
    cached = {}
    for cell in cells:
        if cell['side'] not in ('current','comparative'):
            accepted.append(cell)
            continue
        pg = cell['page']
        if not isinstance(end,date) or cell['term'] not in TERMS or cell['unit'] not in SCALE or not 1<=pg<=len(doc):
            rejected.append(dict(cell, reason='unknown_period_field_unit_or_page'))
            continue
        prior = date(end.year-1,12,31) if TERMS[cell['term']][0]=='balance' else end.replace(year=end.year-1)
        expected = end if cell['side']=='current' else prior
        if str(cell.get('part'))!=str(expected):
            rejected.append(dict(cell,reason='period_does_not_match_claimed_role'))
            continue
        for i in range(max(1,pg-4),pg+1):
            if i not in cached:
                cached[i] = _layout(doc[i-1])
        layouts = {i:cached[i] for i in range(max(1,pg-4),pg+1)}
        reason,physical = _check_cell(cell,end,layouts)
        if reason=='amount_does_not_match_physical_column' and repair_swapped_columns:
            opposite = 'comparative' if cell['side']=='current' else 'current'
            partners = [other for other in cells if other['term']==cell['term'] and
                        other['page']==pg and other['side']==opposite and other['unit']==cell['unit'] and
                        other.get('scope')==cell.get('scope') and str(other.get('part'))==str(prior if opposite=='comparative' else end)]
            if len(partners)==1 and Decimal(str(partners[0]['amt']))==physical:
                their_reason,their_value = _check_cell(partners[0],end,layouts)
                if their_reason==reason and their_value==Decimal(str(cell['amt'])):
                    accepted.append(dict(cell,amt=str(physical),basis=(cell.get('basis') or 'printed')+'|physical_column_swap'))
                    continue
        if reason:
            rejected.append(dict(cell,reason=reason))
        else:
            accepted.append(cell)
    return accepted,rejected


def verify_printed_file(path, cells, end, *, repair_swapped_columns=False):
    """File-entry variant for immutable first-pass receipts and parser workers."""
    import fitz
    with fitz.open(path) as doc:
        return verify_printed_cells(doc, cells, end, repair_swapped_columns=repair_swapped_columns)


# Immutable public reports selected after checking the old non-null amounts. Values are
# read from the signed pages and vendor snapshots at runtime. The reviewed end date
# limits each correction to the old checkpoint's own main-report period.
REVIEWED_REPORTS = (
    ('002008.SZ','2023-09-30','2023-10-24','2024-04-18','1218122641',
     '1e00cb13f5885ee48dc7799ce53222bc70844ead82057e4b293fac2d9bf2e6f9',
     {'assets':7,'liabilities':8,'parent_equity':8,'ordinary_book':8,'profit':9},118),
    ('002092.SZ','2020-12-31','2021-04-10','2021-04-29','1209669039',
     '41c83193360f19999c0cd56071f1a5cf5e5008a747be3b18442e3c14cdd4aa52',{'revenue':148},14),
    ('002092.SZ','2021-12-31','2022-02-17','2022-04-29','1212386396',
     'b9d928ca085802aff56c20c7957f7be05d4be5874157185e9a769f4918694fe0',
     {'assets':147,'parent_equity':149,'profit':152,'revenue':151},49),
    ('002614.SZ','2022-03-31','2022-04-28','2022-08-25','1213172685',
     '5f6a3387fb963eefd31714c649af6ca5271c9a140d89f7ecedeaa3c015133661',{'revenue':8},81),
    ('300083.SZ','2022-06-30','2022-08-26','2022-10-26','1214410890',
     'd8d5bbb5d1603c491a6d8a4ff5232f4c069aeef35f3fcc2d0ad2e38cc85e7a62',
     {'assets':69,'liabilities':70,'ocf':77,'profit':74},37),
    ('600141.SH','2020-12-31','2021-04-27','2021-04-29','1209818263',
     'a88e996061ebcdca6e7334e8cfaa392aa2d8461706ee11cfbca1842322363bd5',{'liabilities':84},2),
    ('603517.SH','2020-12-31','2021-04-16','2021-04-27','1209700784',
     '9134b1e34fa25360acce0547bde4ff6b823bf8bae6c097ccd7a0cebd083e4b97',{'assets':69},7),
)
INPUT_COLUMNS = {'assets':'assets_end_cny','liabilities':'liabilities_end_cny',
                 'ordinary_book':'ordinary_book_cny','parent_equity':'parent_equity_end_cny',
                 'profit':'consolidated_profit_ytd_cny','revenue':'revenue_ytd_cny','ocf':'operating_cashflow_ytd_cny'}


def _source_interval(term, versions, old_rows, pub, last, expected):
    """An already-public, individually corroborated amount versus a later vendor edition."""
    start = [r for r in versions if r[0]==pub]
    if len(start)!=1 or start[0][1]!=0 or start[0][2]!='pass':
        raise ValueError('Reviewed first-disclosure edition changed')
    current, = start
    at_pub = current[4]
    if at_pub is None:
        raise ValueError('No reviewed original amount')
    if len(old_rows)!=1 or old_rows[0][1:]!=(expected,expected):
        raise ValueError('Reviewed old amount or original candidate keys changed')
    used = old_rows[0][0]
    changed = [r for r in versions if r[0]>pub and
               (r[4]!=at_pub or r[2]!='pass')]
    if (not changed or changed[0][0]<last or changed[0][4]!=used
            or sum(r[0]==changed[0][0] for r in versions)!=1 or at_pub==used):
        raise ValueError('Competing, earlier or missing later edition for '+term)
    return at_pub,used,current[3],changed[0][3]


def confirmed_balance_repair_intervals(settings, pins=None):
    """Return frozen original-confirmed term intervals. Use (pub, last_day], same main part,
    and an exact replaced_amount match. A later main report needs its own component review.
    No inputs, old releases or databases are changed.
    """
    import duckdb
    from .bulk_month import fingerprint
    from .ml_complete_queue import NAME, RELEASE, read
    from .published_experiments import PublicationReader
    from .style_coverage_sources import TERMS as NATIVE

    pins = read(RELEASE) if pins is None else pins
    reader = PublicationReader(settings)
    local = reader.json(pins['local'])
    panda = reader.json(local['dependencies']['financial'])
    history = reader.json(local['dependencies']['history'])
    catalog = reader.json(history['dependencies']['catalog'])
    wide = reader.json(catalog['dependencies']['wide'])
    months = reader.json(pins['local_panel'])['months']
    result = []
    with duckdb.connect(config={'threads':2}) as conn:
        for symbol,period,day,through,aid,sha,pages,expected in REVIEWED_REPORTS:
            part,pub,last = map(date.fromisoformat,(period,day,through))
            qtr = f'{part.year}q{(part.month+2)//3}'
            url = f'https://static.cninfo.com.cn/finalpage/{day}/{aid}.PDF'
            key = fingerprint([symbol,day,url])
            blob = settings.raw/'official_filings'/NAME/'pdf_by_url'/key[:2]/(key+'.pdf')
            path = reader.file({'path':blob.relative_to(settings.warehouse).as_posix(),'sha256':sha})
            src = [str(reader.file(r['file'])) for r in panda['partitions'] if qtr in r['periods']]
            inputs = [str(reader.file(reader.json(ref)['outputs']['financial_inputs']))
                      for month,ref in months.items() if day[:7]<=month<=through[:7]]
            cells, records = [], []
            for term,page in pages.items():
                native,table,code = NATIVE['parent_equity' if term=='ordinary_book' else term]
                cs = [str(reader.file(r['parquet'])) for r in wide['parts'][table].values()]
                instrument = ',A003112000::DECIMAL(32,2)' if term=='ordinary_book' else ''
                csrows = conn.execute(f"""SELECT src_member,src_start,{code}::DECIMAL(32,2){instrument}
                       FROM read_parquet(?) WHERE Stkcd=? AND Accper::DATE=? AND Typrep='A'""",
                       [cs,symbol[:6],part]).fetchall()
                if len(csrows)!=1 or csrows[0][2] is None:
                    raise ValueError('Missing or competing CSMAR consolidated row')
                tool = csrows[0][3] if term=='ordinary_book' else Decimal(0)
                if tool is None or tool<0:
                    raise ValueError('Unknown nonordinary equity instruments')
                versions = conn.execute(f"""SELECT announced_on::DATE,if_adjusted,balance_check,version_id,
                      {native}::DECIMAL(32,2)-?::DECIMAL(32,2) FROM read_parquet(?)
                      WHERE security_id=? AND stock_code=? AND report_end::DATE=? AND announced_on::DATE>=?
                      ORDER BY announced_on""",[tool,src,symbol,symbol,part,pub]).fetchall()
                col = INPUT_COLUMNS[term]
                old_rows = conn.execute(f"""SELECT {col}::DECIMAL(32,2),count(*),count(DISTINCT trade_date)
                      FROM read_parquet(?) WHERE stock_code=? AND security_id=? AND first_disclosure=?
                      AND report_period=? AND trade_date::DATE>? AND trade_date::DATE<=? GROUP BY 1""",
                      [inputs,symbol,symbol,pub,part,pub,last]).fetchall()
                amt,used,first_id,later_id = _source_interval(term,versions,old_rows,pub,last,expected)
                cell = dict(term=term,part=period,side='current',page=page,amt=str(amt),unit='元',
                            scope='consolidated',period_basis='instant' if TERMS[term][0]=='balance' else 'ytd')
                cells.append(cell)
                witness = '|'.join((url,sha+'@'+str(page),first_id,later_id,csrows[0][0]+'@'+str(csrows[0][1])))
                records.append(dict(sid=symbol,part=part,pub=pub,last_day=last,term=term,amt=amt,
                                    replaced_amount=used,route='reviewed_original_before_later_balance',witness=witness))
            ok,rejected = verify_printed_file(path,cells,part)
            if rejected or len(ok)!=len(cells):
                raise ValueError('Reviewed original differs from its physical column: '+aid)
            result.extend(records)
    return result
