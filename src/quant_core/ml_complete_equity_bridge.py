"""Reconcile ordinary book from the complete consolidated equity section of a traced filing."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re

from .bulk_month import fingerprint
from .csmar_financial import read
from .financial_disclosure import compact, HEADING, VALUES
from .ml_complete_field_repairs import _check_cell, _header_roles, _heading, _layout, _row_labels
from .ml_complete_print import AMOUNT, EQUITY_LABELS, NONCOMMON, SCALE, book_from_columns
from .ml_complete_queue import NAME, bind_ref
from .style_coverage_sources import bind


EQUITY_HEAD = {'所有者权益','股东权益','所有者权益(或股东权益)'}
PARENT = ('归属于母公司所有者权益','归属于母公司股东权益')
TOOLS = {'其他权益工具','其他权益工具合计'}
HEADER = re.compile(r'^(?:.{0,60}(?:股份有限公司|集团有限公司))?20\d{2}年(?:年度|半年度|第[一三]季度)报告(?:全文)?$')


def _column_order(layouts, page, parent, end):
    """Require the same physical group table, year headers and matching printed subtotal."""
    if _check_cell(parent,end,layouts)[0] is not None:
        return None
    orders = set()
    for _,height in _row_labels(layouts[page],'parent_equity','parent_equity'):
        titles = [(n,y,scope,tab) for n,rows in layouts.items() for _,y,_,text in rows
                  if (n,y)<(page,height) and (h:=_heading(text)) for scope,tab in [h]]
        if not titles:
            continue
        n,y,scope,tab = max(titles,key=lambda t:(t[0],t[1]))
        if (scope,tab)!=('合并','balance'):
            continue
        orders.update(_header_roles(layouts,n,y,page,height,'balance',end))
    return orders.pop() if len(orders)==1 else None


def _signed(token):
    return Decimal(token.replace(',','').replace('(','-').replace(')',''))


def reconcile_rows(section,ordered_roles,parent):
    """Check each line, child instruments and the exact closure already used for IPO annexes."""
    if not ordered_roles or sorted(ordered_roles) not in (['comparative','current'],['current','opening']):
        return None
    col=ordered_roles.index('current')
    seen=set()
    subtotal=None
    instrument_page=None
    children=Decimal(0)
    components=[]
    for page,line in section[1:-1]:
        match=VALUES.search(line)
        name=compact(line[:match.start()] if match else line)
        if name in seen or name not in EQUITY_LABELS and name not in NONCOMMON:
            return None
        seen.add(name)
        if not match:
            continue
        tokens=AMOUNT.findall(match[1])
        if len(tokens)!=2:
            return None
        amount=_signed(tokens[col])*SCALE[parent['unit']]
        components.append(f'{page}:{name}={amount}')
        if name in TOOLS:
            if subtotal is not None or amount<0:
                return None
            subtotal,instrument_page=amount,page
        elif name in NONCOMMON:
            if amount<0:
                return None
            children+=amount
    if (subtotal is None and children!=0) or subtotal is not None and children>subtotal:
        return None
    # Only the current column is a candidate here. The other physical column may
    # denote an explicitly adjusted opening and must keep its own role.
    rows=book_from_columns(section,ordered_roles,{'current':parent},parent['unit'])
    if len(rows)!=1:
        return None
    ordinary=Decimal(rows[0]['amt'])
    return dict(ordinary=ordinary,nonordinary=Decimal(parent['amt'])-ordinary,
                method='explicit_instrument' if subtotal is not None else 'reconciled_components',
                component_page=section[0][0],instrument_page=instrument_page,column_number=col+1,
                components='|'.join(components))


def printed_book(doc,parent,end):
    pg=parent['page']
    if parent.get('unit') not in SCALE or not 1<=pg<=len(doc) or parent['side']!='current' or str(end)!=str(parent['part']):
        return None
    numbers=range(max(1,pg-4),pg+1)
    layouts={n:_layout(doc[n-1]) for n in numbers}
    roles=_column_order(layouts,pg,parent,end)
    if not roles:
        return None
    pages={n:[s for s in doc[n-1].get_text(sort=True).splitlines() if compact(s)] for n in numbers}
    top_headers={compact(lines[0]) for lines in pages.values() if lines and HEADER.fullmatch(compact(lines[0]))}
    lines=[]
    for n,rows in pages.items():
        for i,raw in enumerate(rows):
            text=compact(raw)
            # Only a repeated statutory report title at the top or the page's
            # actual number at the bottom may interrupt a reconciled section.
            if i==0 and text in top_headers and sum(bool(z) and compact(z[0])==text for z in pages.values())>=2:
                continue
            if i==len(rows)-1 and re.fullmatch(fr'{n}(?:/{len(doc)})?',text):
                continue
            lines.append((n,raw))
    ends=[i for i,(n,line) in enumerate(lines) if n==pg and compact(line).startswith(PARENT)]
    if len(ends)!=1:
        return None
    end_i=ends[0]
    starts=[i for i,(_,line) in enumerate(lines[:end_i]) if compact(line).rstrip(':') in EQUITY_HEAD]
    if not starts:
        return None
    section=lines[starts[-1]:end_i+1]
    if any(HEADING.fullmatch(compact(line)) for _,line in section):
        return None
    return reconcile_rows(section,roles,parent)


def _receipt_stores(reader,pins,filing):
    """Reproduce the two writers' cache addresses from their immutable manifests."""
    deps=filing['dependencies']
    campaign=deps.get('campaign')
    if campaign is not None and campaign!=pins.get('filing_campaign'):
        raise ValueError('Equity closure references a different filing campaign')
    first=reader.json(campaign)['dependencies'] if campaign is not None else deps
    parser={k:v for k,v in first.items() if k not in ('directory','prior_filings')}
    store=reader.settings.raw/'official_filings'/NAME/'documents'
    paths=[store/fingerprint(parser)]
    if campaign is not None:
        paths.append(store/fingerprint(dict(stage=fingerprint(deps),parser=parser)))
    return paths


def _source_pdf(reader,stores,did,sid,pub,url,sha):
    """The final trace binds the original bytes even when one cache points at an older URL edition."""
    if fingerprint([sid,str(pub),url])!=did:
        raise ValueError('Equity filing identity differs from its trace')
    for folder in stores:
        path=folder/'receipts'/did[:2]/(did+'.json')
        if not path.exists():
            continue
        rec=read(path)
        if (rec['sid'],rec['pub'],rec['url'])!=(sid,str(pub),url):
            raise ValueError('Equity receipt and final trace identity differ')
        if (rec.get('document') or {}).get('sha256')!=sha:
            continue
        if rec.get('status')!='located_fields' or rec.get('error') or rec['kind'] not in ('report','corrected_report'):
            raise ValueError('Equity receipt and final traced regular-report fields differ')
        return reader.file(rec['document'])
    # All current-column anchors in print9 were emitted only from validated regular
    # reports. The final field, period, issuer/day/URL and PDF SHA remain pinned.
    key=stores[0].parent.parent/'pdf_by_url'/did[:2]/(did+'.json')
    sidecar=read(key) if key.exists() else {}
    doc=sidecar.get('document') or {}
    if sidecar.get('url')!=url or doc.get('sha256')!=sha:
        raise ValueError('Frozen original for equity field is missing or has a different edition')
    return reader.file(doc)


def add_equity_bridges(con,reader,pins):
    """Append dated book candidates before make_intervals. Keep attempted documents in equity_bridge_audit."""
    filing=reader.json(pins['filings'])
    stores=_receipt_stores(reader,pins,filing)
    bind_ref(con,reader,'equity_traces',filing['outputs']['traces'])
    local=reader.json(pins['local_panel'])
    bind(con,'equity_local_gaps',[reader.file(reader.json(month)['outputs']['gap_decisions'])
                                 for month in local['months'].values()])
    con.execute("""CREATE OR REPLACE TEMP TABLE equity_missing AS
        SELECT security_id sid,report_period part,min(trade_date::DATE) lo,max(trade_date::DATE) hi
        FROM equity_local_gaps WHERE factor='bp' AND disposition<>'recovered' GROUP BY 1,2""")
    con.execute("""CREATE OR REPLACE TEMP TABLE equity_bridge_audit(
        sid VARCHAR,part DATE,pub DATE,document_id VARCHAR,sha VARCHAR,witness VARCHAR,received VARCHAR,
        parent DECIMAL(32,2),upper_day DATE,panda_version VARCHAR,pdf_page INTEGER,
        method VARCHAR,ordinary DECIMAL(32,2),nonordinary DECIMAL(32,2),component_page INTEGER,
        instrument_page INTEGER,column_number INTEGER,components VARCHAR)""")
    targets=con.execute("""WITH parent AS (
        SELECT DISTINCT p.sid,p.part,p.pub,p.amt,p.witness,p.received,p.doc_id,src.sha,src.url
        FROM print9 p JOIN target t ON (p.sid,p.part)=(t.sid,t.part) AND t.term='ordinary_book' AND p.pub<t.hi
        JOIN equity_traces src ON (src.id,src.sid,src.pub)=(p.doc_id,p.sid,p.pub)
            AND src.sha=split_part(p.witness,'@',1) AND src.status='located_fields' AND src.error IS NULL
        WHERE p.term='parent_equity' AND p.route='printed_current' AND p.part=p.carrier AND p.pub>=p.part
            AND p.template='general_only' AND p.entity IS NULL
            AND EXISTS (SELECT 1 FROM equity_missing g WHERE g.sid=p.sid AND p.pub<g.hi
                AND g.lo<=t.hi AND t.lo<=g.hi AND (g.part=p.part OR g.part IS NULL))
            AND NOT EXISTS (SELECT 1 FROM print9 b WHERE (b.doc_id,b.part,b.pub,b.term)=(p.doc_id,p.part,p.pub,'ordinary_book'))
        QUALIFY count(DISTINCT p.amt) OVER(PARTITION BY p.sid,p.part,p.pub)=1
    ), eligible AS (
        SELECT p.*,s.version_id FROM parent p JOIN ps s ON (s.security_id,s.stock_code,s.part,s.pub)=(p.sid,p.sid,p.part,p.pub)
        WHERE s.copies=1 AND s.if_adjusted=0 AND s.balance_check='pass'
            AND s.parent_equity::DECIMAL(32,2)=p.amt
            AND s.reported_currency IN ('CNY','unspecified_by_supplier') AND s.reported_unit IN ('元','unspecified_by_supplier')
            AND s.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
            AND NOT EXISTS(SELECT 1 FROM ps bad WHERE bad.security_id=p.sid AND bad.part=p.part AND bad.pub IS NULL)
            AND NOT EXISTS(SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term)=(p.sid,p.part,'parent_equity')
                AND f.starts=p.pub+1 AND (f.route='same_day_amount_conflict' OR f.amount IS NOT NULL AND f.amount<>p.amt))
            AND NOT EXISTS(SELECT 1 FROM candidates o WHERE (o.sid,o.part,o.pub,o.template,o.term)=
                 (p.sid,p.part,p.pub,'general_only','parent_equity') AND o.amt<>p.amt)
            AND NOT EXISTS(SELECT 1 FROM journal j WHERE j.security_id=p.sid AND j.field='parent_equity'
                 AND j.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND j.disclosure_date=p.pub
                 AND (j.status<>'valid' OR j.value IS DISTINCT FROM p.amt))
    ) SELECT e.sid,e.part,e.pub,e.amt,e.witness,e.received,e.doc_id,e.sha,e.url,e.version_id,
        (SELECT min(s.pub) FROM ps s WHERE s.security_id=e.sid AND s.part=e.part AND s.pub>e.pub) upper_day
        FROM eligible e ORDER BY e.doc_id,e.witness""").fetchall()
    import fitz
    docs=defaultdict(list)
    for row in targets:
        docs[row[6]].append(row)
    records=[]
    for did,rows in docs.items():
        sid,part,pub,_,_,_,_,sha,url,_,_=rows[0]
        with fitz.open(_source_pdf(reader,stores,did,sid,pub,url,sha)) as document:
            for sid,part,pub,amt,witness,received,did,sha,_,version,upper in rows:
                prefix=witness.split('|')
                page=int(prefix[0].split('@')[1]);unit=prefix[1]
                parent=dict(term='parent_equity',amt=str(amt),page=page,unit=unit,side='current',part=str(part))
                found=printed_book(document,parent,part) or {}
                records.append((sid,part,pub,did,sha,witness,received,amt,upper,version,page,
                    found.get('method','incomplete_or_ambiguous'),found.get('ordinary'),found.get('nonordinary'),
                    found.get('component_page'),found.get('instrument_page'),found.get('column_number'),found.get('components')))
    if records:
        con.executemany('INSERT INTO equity_bridge_audit VALUES ('+','.join('?' for _ in records[0])+')',records)
    con.execute("""INSERT INTO candidates SELECT DISTINCT sid,part,'ordinary_book',pub,ordinary,part,'general_only',NULL,
        'printed_equity_bridge',concat_ws('|',witness,'book='||method,'firstpage='||component_page::VARCHAR,
            'column='||column_number::VARCHAR,'instrument='||nonordinary::VARCHAR,'panda='||panda_version),
        received,upper_day FROM equity_bridge_audit WHERE ordinary IS NOT NULL""")
    return len(records)
