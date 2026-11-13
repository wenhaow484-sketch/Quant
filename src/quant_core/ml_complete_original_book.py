"""Confirm three original interim ordinary-equity amounts in the frozen later-value review."""
from datetime import date
from decimal import Decimal
import re

from .bulk_month import fingerprint
from .financial_disclosure import compact
from .ml_complete_equity_bridge import _column_order, _receipt_stores, _source_pdf, printed_book
from .ml_complete_field_repairs import _layout
from .ml_complete_print import EQUITY_LABELS, NONCOMMON


# Immutable, human-checked original, subtotal page, and the two actual supplier editions.
ORIGINALS = (
    ('002057.SZ','2022-06-30','2022-08-22','2023-04-29','1214342357',
     'a0642ec7c023eb0962264f33aab8947dc4380680ea85cd286731ab9a2a440c12',47,
     '5ef8090b94b39ab2648b89abea8e44f12ce75386e1550e965624db6e5bf63a9d',
     '445882bc2fbe23d61a3fc79684e456a3ae2a0140b73f516c9eb05828276525a4',43),
    ('002688.SZ','2021-06-30','2021-08-24','2022-04-22','1210829957',
     '4075861d92ba87953165c1178641a68c1c514defc3c95f487fae81b1650f6378',57,
     'f4e97ebce3162ff5fc6d53b07c7d3c6bfcdbc44e1bffe95b33b19328823148c4',
     '69398a5248faf709009312fd17f51380d01711f822bf1cd8023f386970f599b1',38),
    ('300083.SZ','2022-06-30','2022-08-26','2023-04-26','1214410890',
     'd8d5bbb5d1603c491a6d8a4ff5232f4c069aeef35f3fcc2d0ad2e38cc85e7a62',71,
     '27a3cadfae945fa72789b18ce8d499e1badd3cd96adba720aea5271fbd6801c3',
     '0807f050d116957d8195b35eba88bfe0557096ee424a9f9b3c7a390d00c9e217',37),
)
DECIMAL=re.compile(r'-?\d[\d,]*\.\d{2}')


def _one_column_closure(doc,parent,part):
    """Read the signed current column from the known printed two-column statement.

    In these originals one treasury-stock row has a current amount and a blank
    comparative. The header, both neighbour rows and row geometry locate that
    amount. The comparative is neither used nor filled.
    """
    pg=parent['page']
    layouts={n:_layout(doc[n-1]) for n in range(max(1,pg-4),pg+1)}
    roles=_column_order(layouts,pg,parent,part)
    if not roles or 'current' not in roles:
        return None
    current=roles.index('current')
    entries=[]
    started=False
    for n in (pg-1,pg):
        places=layouts[n]
        words=doc[n-1].get_text('words')
        for x,y,r,t in sorted(places,key=lambda a:(a[1],a[0])):
            if t.rstrip(':') in ('所有者权益','所有者权益(或股东权益)','股东权益'):
                started=True
                entries=[]
                continue
            if not started:
                continue
            if t.startswith(('归属于母公司所有者权益','归属于母公司股东权益')):
                started=False
                break
            if t not in EQUITY_LABELS and t not in NONCOMMON:
                # Fail on any additional caption in the equity section. A purely numeric
                # word is picked up below; these signed reports have standard page furniture.
                if re.search(r'[\u4e00-\u9fff]',t) and not re.fullmatch(r'.{1,70}股份有限公司20\d{2}年半年度报告全文',t):
                    return None
                continue
            amounts=sorted((a[0],a[2],Decimal(compact(a[4]).replace(',',''))) for a in words
                           if a[0]>r and abs((a[1]+a[3])/2-y)<=7 and DECIMAL.fullmatch(compact(a[4])))
            entries.append((n,t,amounts))
    if started or not entries or len({e[1] for e in entries})!=len(entries):
        return None
    sparse=[i for i,(_,_,nums) in enumerate(entries) if len(nums)==1]
    if len(sparse)!=1 or entries[sparse[0]][1]!='减:库存股':
        return None
    i=sparse[0]
    if not 0<i<len(entries)-1:
        return None
    before,treasury,after=entries[i-1:i+2]
    if not (before[0]==treasury[0]==after[0] and before[1]=='资本公积' and after[1]=='其他综合收益'
            and len(before[2])==len(after[2])==2):
        return None
    if max(abs(neighbour[2][current][1]-treasury[2][0][1]) for neighbour in (before,after))>2:
        return None
    ordinary=Decimal(0)
    components=[]
    for n,name,nums in entries:
        if name in NONCOMMON:
            if nums:
                return None
            continue
        if not nums:
            continue
        if len(nums)==2:
            amount=nums[current][2]
        elif name=='减:库存股' and len(nums)==1:
            amount=nums[0][2]
        else:
            return None
        ordinary+=EQUITY_LABELS[name]*amount
        components.append(f'{n}:{name}={amount}')
    if len(components)<4 or ordinary!=Decimal(parent['amt']):
        return None
    return dict(ordinary=ordinary,nonordinary=Decimal(0),method='current_column_components',
                column_number=current+1,component_page=entries[0][0],components='|'.join(components))


def confirm_original_books(con,reader,pins):
    """Replace provisional nulls only on matching verified_future_rows keys and original editions."""
    import fitz
    con.execute("""CREATE TEMP TABLE original_book_review(sid VARCHAR,part DATE,pub DATE,until_day DATE,
        edition VARCHAR,future_edition VARCHAR,sha VARCHAR,url VARCHAR,pdf_page INTEGER,field_proof VARCHAR,
        old_amount DECIMAL(32,2),parent DECIMAL(32,2),ordinary DECIMAL(32,2),nonordinary DECIMAL(32,2),
        method VARCHAR,column_number INTEGER,component_page INTEGER,components VARCHAR,book_proof VARCHAR,days INTEGER)""")
    stores=_receipt_stores(reader,pins,reader.json(pins['filings']))
    for sid,period,day,until,aid,sha,page,edition,future,expected in ORIGINALS:
        part,pub,cutoff=map(date.fromisoformat,(period,day,until))
        url=f'https://static.cninfo.com.cn/finalpage/{day}/{aid}.PDF'
        field=f'{sha}@{page}|元|consolidated|instant|printed'
        matched=con.execute("""SELECT old_amount,original_supplier_cny,count(*),count(DISTINCT trade_date)
            FROM future_review WHERE security_id=? AND part=? AND report_period=part AND public_day=?
            AND valid_through=? AND future_pub=valid_through AND edition=? AND future_edition=?
            AND field_proof=? AND url=? AND role='book' AND term='ordinary_book' AND underlying_term='parent_equity'
            AND decision='future_parent_in_ordinary_book_bridge' AND verified_amount IS NULL AND book_proof IS NULL
            AND trade_date::DATE>public_day AND trade_date::DATE<=valid_through GROUP BY 1,2""",
            [sid,part,pub,cutoff,edition,future,field,url]).fetchall()
        if not matched:
            continue
        if len(matched)!=1 or matched[0][2:]!=(expected,expected):
            raise ValueError('Reviewed original book candidate window differs for '+sid)
        old,amount,_,_=matched[0]
        did=fingerprint([sid,day,url])
        ref=_source_pdf(reader,stores,did,sid,pub,url,sha)
        parent=dict(amt=str(amount),unit='元',part=period,side='current',page=page,term='parent_equity')
        with fitz.open(ref) as doc:
            result=printed_book(doc,parent,part) or _one_column_closure(doc,parent,part)
        if not result or result['ordinary']+result['nonordinary']!=amount:
            raise ValueError('Signed parent equity and ordinary components do not reconcile for '+sid)
        proof=(f"{field}|ordinary_equity:{result['method']}|column={result['column_number']}"
               f"|firstpage={result['component_page']}|{result['components']}")
        con.execute('INSERT INTO original_book_review VALUES ('+','.join('?' for _ in range(20))+')',
            [sid,part,pub,cutoff,edition,future,sha,url,page,field,old,amount,result['ordinary'],result['nonordinary'],
             result['method'],result['column_number'],result['component_page'],result['components'],proof,expected])
    con.execute("""UPDATE future_review a SET verified_amount=b.ordinary,book_proof=b.book_proof,
            decision='original_and_same_day_supplier' FROM original_book_review b
        WHERE (a.security_id,a.report_period,a.part,a.public_day,a.valid_through,a.future_pub,a.edition,a.future_edition,
               a.field_proof,a.url,a.old_amount,a.original_supplier_cny)=
              (b.sid,b.part,b.part,b.pub,b.until_day,b.until_day,b.edition,b.future_edition,
               b.field_proof,b.url,b.old_amount,b.parent)
          AND a.trade_date::DATE>b.pub AND a.trade_date::DATE<=b.until_day AND a.role='book' AND a.term='ordinary_book'
          AND a.underlying_term='parent_equity' AND a.decision='future_parent_in_ordinary_book_bridge'
          AND a.verified_amount IS NULL AND a.book_proof IS NULL""")
    con.execute("""CREATE OR REPLACE TEMP TABLE repair_source_summary AS
        SELECT decision,count(*) AS field_days,count(DISTINCT(security_id,trade_date)) AS security_days,
        count(DISTINCT security_id) AS issuers FROM future_review GROUP BY 1""")
    return con.execute('SELECT coalesce(sum(days),0) FROM original_book_review').fetchone()[0]
