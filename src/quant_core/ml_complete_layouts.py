"""Alternate printed layouts, including four-column group/company tables in financial filings."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re

from .financial_disclosure import compact, HEADING, TABLE, PREFIX, LABELS, VALUES
from .financial_repair_pages import dated_cells
from .ml_complete_print import AMOUNT, END_MONTH, FIELDS, INSTANT, SCALE, UNIT, period_columns

COMBINED=re.compile(r'^(?:[一二三四五六七八九十\d、.()]+)?合并(?:及|和)母公司(资产负债表|利润表|现金流量表)(?:\(未经审计\)|\(续\))*$')


def cash_basis(body):
    """Explicit presentation currency, including issuers with foreign-currency subsidiaries."""
    return bool(re.search(r'本(?:公司|集团)(?:采用|以|使用)人民币(?:作为|为)(?:记账本位币|列报货币)|'
        r'本(?:公司|集团)(?:的)?(?:记账本位币|列报货币)(?:为|是)人民币|(?:编制|本)财务报表.{0,18}(?:折算为人民币|以人民币列示)',body))


def two_periods(header,table,end,both):
    """Return source column indexes, accounting periods and roles after identifying the header."""
    y,m=end.year,end.month
    prev=date(y-1,12,31) if table=='balance' else date(y-1,m,END_MONTH[m])
    text=compact(' '.join(header))
    if any(word in text for word in ('调整金额','调整数','调整前','调整后','过渡日','重述前','重述后')):
        return ()
    # A group of two columns and a separate two-column parent group. Validate each date
    # ordering independently, then select only the earlier-labelled group columns.
    if both:
        scope=next((compact(l) for l in header if '本集团' in l and '本公司' in l),None)
        if scope not in ('本集团本公司','本公司本集团'):return ()
        start=0 if scope=='本集团本公司' else 2
        years=next((re.findall(r'(20\d{2})年',compact(l)) for l in header if len(re.findall(r'20\d{2}年',compact(l)))==4),[])
        if years!=[str(y),str(y-1)]*2:return ()
        if table=='balance':
            mm=next((re.findall(r'(\d{1,2})月(\d{1,2})日',compact(l)) for l in header
                     if len(re.findall(r'\d{1,2}月\d{1,2}日',compact(l)))==4),[])
            if [(int(a),int(b)) for a,b in mm]!=[(m,END_MONTH[m]),(12,31)]*2:return ()
        elif not (re.search(fr'截至(?:{y}年)?0?{m}月{END_MONTH[m]}日止(?:{m}|'+{3:'三',6:'六',9:'九',12:'十二'}[m]+r')个月',text)
                  or m==12 and f'{y}年度' in text):
            return ()
        return ((start,end,'current'),(start+1,prev,'comparative'))
    if table=='balance':
        direct=period_columns(header,'balance')
        if len(direct)==2 and set(direct)=={end,prev}:
            return tuple((i,d,'current' if d==end else 'comparative') for i,d in enumerate(direct))
        # An explicit January 1 opening amount is never the previous December closing amount.
        # The same table can still establish its independently labelled current balance.
        for line in header:
            dates=INSTANT.findall(line)
            if len(dates)==2:
                ordered=[date(int(y0),int(m0),int(d0)) for y0,m0,d0 in dates]
                if set(ordered)=={end,date(y,1,1)}:
                    return ((ordered.index(end),end,'current'),)
    else:
        direct=period_columns(header,'income')
        if len(direct)==2 and set(direct)=={end,prev}:
            return tuple((i,d,'current' if d==end else 'comparative') for i,d in enumerate(direct))
        if ('本期数上年同期数' in text or '本期金额上年同期金额' in text) and re.search(fr'{y}年0?1[-—至]0?{m}月',text):
            return ((0,end,'current'),(1,prev,'comparative'))
    return ()


def alternate_cells(doc,end,fields,*,prior_basis=None,item=None):
    texts=[p.get_text() for p in doc]
    body=compact(''.join(texts))
    cas=bool(re.search(r'遵循.{0,12}企业会计准则|按照.{0,16}企业会计准则|根据.{0,16}企业会计准则',body))
    if re.search(r'本(?:公司|集团)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',body):return []
    if not cas and not prior_basis:return []
    cny=cash_basis(body)
    results=defaultdict(list)
    if item is not None:
        # The earlier repair's separate parser also verifies primary period vs. adjusted opening.
        for v in dated_cells([p.get_text(sort=True) for p in doc],item):
            quarter=v['report_period'];m=3*int(quarter[-1]);part=date(int(quarter[:4]),m,END_MONTH[m])
            results[part,v['field']].append(dict(part=str(part),term=fields[v['field']],amt=str(v['amount_cny']),
                unit=v['original_unit'],page=v['pdf_page'],side=v['column'],carrier_period=str(end),scope=v['scope'],
                period_basis=v['period_basis'],basis=prior_basis or 'explicit_cas_currency'))
    for pg,plain in enumerate(texts):
        if not any(name in compact(plain) for name in TABLE):continue
        lines=[l for l in doc[pg].get_text(sort=True).splitlines() if l.strip()]
        for i,l in enumerate(lines):
            comb=COMBINED.fullmatch(compact(l))
            heading=HEADING.fullmatch(compact(l))
            if not comb and (not heading or heading[1]!='合并' or heading[2] not in TABLE):continue
            tab=TABLE[comb[1] if comb else heading[2]]
            header=lines[i+1:i+12]
            match=UNIT.search(compact(''.join(header)))
            if not match or not (cny or any('人民币' in k for k in header) or prior_basis):continue
            cols=two_periods(header,tab,end,bool(comb))
            if not cols:continue
            unit=match[1]
            section=[(pg+1,line) for line in lines[i+1:]]
            for p in range(pg+1,min(pg+4,len(doc))):
                section.extend((p+1,line) for line in doc[p].get_text(sort=True).splitlines())
            for page_number,line in section:
                if HEADING.fullmatch(compact(line)) or COMBINED.fullmatch(compact(line)):break
                numbers=VALUES.search(line)
                if not numbers:continue
                amounts=AMOUNT.findall(numbers[1])
                if len(amounts)!=(4 if comb else 2):continue
                label=PREFIX.sub('',compact(line[:numbers.start()]))
                for f in FIELDS[tab]:
                    if not re.fullmatch('(?:'+LABELS[f]+r')(?:\((?:净亏损|亏损|损失).*\))?',label):continue
                    for idx,part,side in cols:
                        token=amounts[idx].replace(',','').replace('(','-').replace(')','')
                        amount=Decimal(token)*SCALE[unit]
                        results[part,f].append(dict(part=str(part),term=fields[f],amt=str(amount),unit=unit,page=page_number,
                            side=side,carrier_period=str(end),scope='consolidated',period_basis='instant' if tab=='balance' else 'ytd',
                            basis='explicit_group_columns' if comb and cas and (cny or '人民币' in ''.join(header))
                                else prior_basis or 'explicit_cas_currency'))
    return [vs[0] for vs in results.values() if len({x['amt'] for x in vs})==1]
