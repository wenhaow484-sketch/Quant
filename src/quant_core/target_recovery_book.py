"""Signed ordinary-share book equity from complete, dated consolidated statements.

Parent equity is an anchor, never a substitute for ordinary equity. Preferred
shares/perpetual instruments stay excluded; signed ordinary equity is retained.
"""
from datetime import date
from decimal import Decimal
from pathlib import Path
import inspect
import re

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact,VALUES
from .identity_alias import ALIAS,OLD,EFFECTIVE,SECURITY_ID,OFFICIAL_SHA
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_equity_bridge import (_column_order,_receipt_stores,_source_pdf,printed_book,HEADER,EQUITY_HEAD,PARENT)
from .ml_complete_field_repairs import _layout
from .ml_complete_issuer_alias import verify_candidate_identity
from .ml_complete_print import EQUITY_LABELS,NONCOMMON,SCALE,AMOUNT
from .ml_complete_queue import bind_ref,read,RELEASE as V9
from .ml_disclosure_queue import V4
from .published_experiments import PublicationReader
from .style_cap_panel import PINS as CAP
from .style_coverage_sources import bind
from .style_panel import save

TOOLS={'其他权益工具','其他权益工具合计'}


def instrument_windows(final,first,flag,declared,events):
    """Date an explicit nonordinary balance without treating blank fields as zero.

    A closed named correction chain can reconstruct older editions. Otherwise the
    final CSMAR amount starts only at its latest declared edition, never earlier.
    """
    if final is None or first is None:return [],'missing_explicit_instrument_or_publication'
    final=Decimal(str(final))
    if final<0:return [],'negative_instrument_requires_named_reconciliation'
    tokens=[s.strip() for s in (declared or '').split(',') if s.strip()]
    try:dates={date.fromisoformat(s) for s in tokens}
    except ValueError:return [],'unparseable_instrument_version_dates'
    related=[e for e in events if e.get('related')]
    if any(e.get('day') is None for e in related):return [],'undated_instrument_revision'
    changes={}
    for e in related:
        if not e.get('ok') or e.get('before') is None or e.get('after') is None:
            changes={};break
        changes.setdefault(e['day'],set()).add((Decimal(str(e['before'])),Decimal(str(e['after']))))
    ordered=sorted(changes)
    pairs=[next(iter(changes[d])) for d in ordered] if all(len(v)==1 for v in changes.values()) else []
    if pairs and dates<=set(ordered) and ordered[0]>first and pairs[-1][1]==final and all(a[1]==b[0] for a,b in zip(pairs,pairs[1:])):
        versions=[(first,pairs[0][0])]+[(d,p[1]) for d,p in zip(ordered,pairs)]
        return [(d,v,versions[i+1][0] if i+1<len(versions) else None) for i,(d,v) in enumerate(versions)],'closed_instrument_correction_chain'
    if flag=='0' and not dates and not related:return [(first,final,None)],'explicit_original_instrument'
    if dates:
        latest=max(dates|{e['day'] for e in related})
        if latest<first:return [],'instrument_version_precedes_first_report'
        return [(latest,final,None)],'explicit_latest_instrument_edition'
    return [],'instrument_historical_version_unresolved'


def add_dated_instruments(con):
    """V2's two independently dated fields; no third ordinary-component proof."""
    con.execute('''CREATE TEMP TABLE parent_packages AS SELECT DISTINCT t.security_id sid,p.part,p.pub,
      p.parent_equity::DECIMAL(32,2) parent,p.version_id,
      (SELECT min(n.pub) FROM packages n WHERE n.security_id IN(t.security_id,t.source_sid)
        AND n.part=p.part AND n.pub>p.pub) last_day
      FROM source_targets t JOIN packages p ON p.security_id IN(t.security_id,t.source_sid)
        AND p.stock_code=t.stock_code AND p.part=t.report_period
      WHERE p.copies=1 AND p.if_adjusted=0 AND p.parent_equity IS NOT NULL AND p.balance_check='pass'
        AND p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier')
        AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')''')
    con.execute('''INSERT INTO candidates SELECT DISTINCT d.security_id,d.report_period,greatest(v.pub,p.pub,d.first_disclosure::DATE),
      least(v.last_day,p.last_day),d.parent_equity_end_cny::DECIMAL(32,2)-v.amt,
      d.parent_equity_end_cny::DECIMAL(32,2),v.amt,'v2_dated_parent_minus_nonordinary',
      concat_ws('|',v.witness,p.version_id,'parent_pub='||p.pub::VARCHAR,'instrument_pub='||v.pub::VARCHAR,
        'main_publication='||d.first_disclosure::VARCHAR)
      FROM days d JOIN instrument_versions v ON v.sid=d.security_id AND v.part=d.report_period
      ASOF JOIN parent_packages p ON p.sid=d.security_id AND p.part=d.report_period AND d.trade_date>p.pub
      WHERE d.cohort='book' AND d.ordinary_book_cny IS NULL AND v.pub<d.trade_date
        AND (v.last_day IS NULL OR v.last_day>=d.trade_date) AND (p.last_day IS NULL OR p.last_day>=d.trade_date)
        AND d.parent_equity_end_cny::DECIMAL(32,2)=p.parent''')


def ordinary_section(section,columns,parent):
    """A complete printed section may explicitly have blank/dash common rows.

    Do not export inferred zero component fields. Accept only the aggregate whose
    displayed ordinary lines plus identified nonordinary tools close exactly to
    the independently anchored parent subtotal, with no unknown section lines.
    """
    if len(columns)!=2 or sorted(columns) not in (['comparative','current'],['current','opening']):return None
    col=columns.index('current');scale=Decimal(SCALE[parent['unit']]);seen=set();values={};blank=[]
    for pg,raw in section[1:-1]:
        text = compact(raw)
        match = VALUES.search(raw)
        if match:
            label=compact(raw[:match.start()]);tokens=AMOUNT.findall(match[1])
        else:
            labels=[label for label in (*EQUITY_LABELS,*NONCOMMON,'其中:永续债') if text.startswith(label)]
            if not labels:return None
            label=max(labels,key=len);tail=text[len(label):]
            if tail and not re.fullmatch(r'[-—－\s]+',tail):return None
            tokens=[]
        if label in ('其中:永续债','其中:优先股'):label=label.split(':',1)[1]
        if label not in EQUITY_LABELS and label not in NONCOMMON or label in seen:return None
        seen.add(label)
        if not tokens:
            blank.append(label);continue
        if len(tokens)!=2:return None
        val=Decimal(tokens[col].replace(',','').replace('(','-').replace(')',''))*scale
        values[label]=val
    capital=set(values)&{'股本','实收资本','实收资本(或股本)'}
    if len(capital)!=1 or '未分配利润' not in values or len(values.keys()&EQUITY_LABELS.keys())<3:return None
    subtotals=[values[k] for k in TOOLS if k in values]
    if len(subtotals)>1:return None
    children=[v for k,v in values.items() if k in NONCOMMON and k not in TOOLS]
    tools=subtotals[0] if subtotals else Decimal(0)
    if tools<0 or any(v<0 for v in children) or (sum(children)>tools):return None
    ordinary=sum(v*EQUITY_LABELS[k] for k,v in values.items() if k in EQUITY_LABELS)
    if ordinary+tools!=Decimal(parent['amt']):return None
    return dict(ordinary=str(ordinary),nonordinary=str(tools),method='complete_printed_equity_section',
                components='|'.join(f'{k}={v}' for k,v in sorted(values.items())),
                printed_blank_rows='|'.join(sorted(blank)),column_number=col+1,component_page=section[0][0])


def instrument_section(section,columns,parent):
    """A named printed total of nonordinary instruments needs no third proof.

    Parent and tools must belong to the same consolidated current-column section.
    A blank tools line is not a numerical zero and cannot enter this path.
    """
    if len(columns)!=2 or sorted(columns) not in (['comparative','current'],['current','opening']):return None
    hits=[]
    children={}
    for page,line in section[1:-1]:
        match=VALUES.search(line)
        if not match:continue
        label=compact(line[:match.start()]).removeprefix('其中:')
        if label not in TOOLS and label not in ('永续债','优先股'):continue
        tokens=AMOUNT.findall(match[1])
        if len(tokens)!=2:return None
        amount=Decimal(tokens[columns.index('current')].replace(',','').replace('(','-').replace(')',''))*Decimal(SCALE[parent['unit']])
        if label in TOOLS:
            hits.append((page,amount))
        elif label in children or amount<0:
            return None
        else:
            children[label]=amount
    if len(hits)!=1 or hits[0][1]<0:return None
    page,amount=hits[0];parent_amount=Decimal(parent['amt'])
    if sum(children.values())>amount:return None
    return dict(ordinary=str(parent_amount-amount),nonordinary=str(amount),method='printed_parent_minus_explicit_instruments',
      component_page=section[0][0],instrument_page=page,column_number=columns.index('current')+1,
      components=f'parent_equity={parent_amount}|other_equity_instruments={amount}')


def parse_book(doc,parent,part):
    original=printed_book(doc,parent,part)
    if original:return {k:str(v) if isinstance(v,Decimal) else v for k,v in original.items()}
    pg=parent['page'];numbers=range(max(1,pg-4),pg+1)
    layouts={n:_layout(doc[n-1]) for n in numbers}
    columns=_column_order(layouts,pg,parent,part)
    if not columns:return None
    pages={n:[line for line in doc[n-1].get_text(sort=True).splitlines() if compact(line)] for n in numbers}
    headers={compact(lines[0]) for lines in pages.values() if lines and HEADER.fullmatch(compact(lines[0]))}
    lines=[]
    for n,rows in pages.items():
        for i,line in enumerate(rows):
            text=compact(line)
            if i==0 and text in headers and sum(bool(a) and compact(a[0])==text for a in pages.values())>=2:continue
            if i==len(rows)-1 and re.fullmatch(fr'{n}(?:/{len(doc)})?',text):continue
            lines.append((n,line))
    ends=[i for i,(n,line) in enumerate(lines) if n==pg and compact(line).startswith(PARENT)]
    if len(ends)!=1:return None
    end=ends[0];starts=[i for i,(_,line) in enumerate(lines[:end]) if compact(line).rstrip(':') in EQUITY_HEAD]
    if not starts:return None
    section=lines[starts[-1]:end+1]
    return instrument_section(section,columns,parent) or ordinary_section(section,columns,parent)


def daily_patches(con):
    """Input days/candidates. Select only exact main-report/current-parent versions."""
    con.execute('''CREATE OR REPLACE TEMP TABLE hits AS SELECT d.month_key,d.ord,d.security_id,d.stock_code,
      d.trade_date,d.report_period,d.price_volume_valid,c.* EXCLUDE(sid,part)
      FROM days d JOIN candidates c ON c.sid=d.security_id AND c.part=d.report_period
      WHERE d.cohort='book' AND d.ordinary_book_cny IS NULL
        AND (d.kind='general_only' OR c.route='v2_dated_parent_minus_nonordinary')
        AND d.first_disclosure<d.trade_date AND d.report_age_days BETWEEN 0 AND 250
        AND d.vendor_positive_market_cap_cny>0 AND c.pub<d.trade_date
        AND (c.last_day IS NULL OR c.last_day>=d.trade_date)
        AND (c.route='previously_verified_ordinary_equity' OR
          (d.parent_equity_end_cny::DECIMAL(32,2)=c.parent
           AND c.ordinary+c.nonordinary=c.parent AND c.nonordinary>=0))''')
    con.execute('''CREATE OR REPLACE TEMP TABLE approved AS SELECT month_key,ord,security_id,stock_code,trade_date,
      report_period,'ordinary_book_cny' AS field,min(ordinary)::DOUBLE AS new_value,max(pub) pub,min(last_day) last_day,
      string_agg(DISTINCT route,'|' ORDER BY route) route,string_agg(DISTINCT witness,'|' ORDER BY witness) witness
      FROM hits GROUP BY 1,2,3,4,5,6 HAVING count(DISTINCT ordinary)=1''')


def publish_book(settings,queue_ref):
    import fitz
    reader=PublicationReader(settings);queue=reader.json(queue_ref);pins=read(V9)
    annual=read('config/annual_recovery_release_v1.json')
    if queue['dependencies']['parent']!=annual['panel'] or annual.get('published') is not True:
        raise ValueError('Book target queue differs from accepted annual overlay')
    evidence=reader.json(pins['evidence']);filings=reader.json(pins['filings']);hist=reader.json(read(V4)['history'])
    deps=dict(queue=queue_ref,parent=annual['panel'],v9_evidence=pins['evidence'],filings=pins['filings'],history=read(V4)['history'],
      books=read(CAP)['sources'],engine=sha256(Path(__file__)),pymupdf=fitz.VersionBind,
      parsers={name:sha256(Path(__file__).with_name(name+'.py')) for name in
        ('ml_complete_equity_bridge','ml_complete_field_repairs','ml_complete_print','ml_complete_issuer_alias')})
    folder=settings.reports/'target_recovery_v1/book'/fingerprint(deps)
    parser_key=fingerprint(dict(section=inspect.getsource(ordinary_section),instruments=inspect.getsource(instrument_section),pdf=inspect.getsource(parse_book),
      anchor_schema='parent_equity-current-with-term-v1',dependencies=deps['parsers']))
    cache=settings.reports/'target_recovery_v1/book_private_cache'/parser_key
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'1GB'}) as con:
            bind_ref(con,reader,'days',queue['outputs']['days'])
            con.execute("CREATE TEMP TABLE targets AS SELECT security_id,stock_code,report_period,min(trade_date::DATE) lo,max(trade_date::DATE) hi FROM days WHERE cohort='book' GROUP BY 1,2,3")
            if con.execute("SELECT count(*) FROM days WHERE cohort='book' AND price_volume_valid").fetchall()[0][0]!=63327:
                raise ValueError('Unexpected fixed BP target denominator')
            if con.execute('SELECT count(*) FROM targets WHERE security_id<>stock_code').fetchall()[0][0]:
                verify_candidate_identity(con,reader,pins)
            con.execute(f'''CREATE TEMP VIEW source_targets AS SELECT *,CASE WHEN security_id=stock_code THEN stock_code
              WHEN security_id='{SECURITY_ID}' AND stock_code='{ALIAS}' AND lo>=DATE '{EFFECTIVE}' THEN stock_code
              ELSE NULL END source_sid FROM targets''')
            bind_ref(con,reader,'proofs',evidence['outputs']['proofs'])
            bind_ref(con,reader,'printed',filings['outputs']['cells']);bind_ref(con,reader,'traces',filings['outputs']['traces'])
            catalog=reader.json(hist['dependencies']['catalog']);bind_ref(con,reader,'events',catalog['events'])
            fields={item['id']:item for item in reader.json(catalog['outputs']['fields'])}
            if fields['csmar.FS_Combas.A003112000']['unit']!='元':
                raise ValueError('Nonordinary-equity source unit changed')
            wide=reader.json(catalog['dependencies']['wide'])
            bind(con,'native_balance',[reader.file(p['parquet']) for p in wide['parts']['FS_Combas'].values()])
            bind_ref(con,reader,'frozen_books',reader.json(read(CAP)['sources'])['outputs']['statements'])
            financial=reader.json(evidence['dependencies']['financial'])
            bind(con,'raw_packages',[reader.file(p['file']) for p in financial['partitions']])
            con.execute('''CREATE TEMP TABLE packages AS SELECT *,report_end::DATE part,announced_on::DATE pub,
              count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies
              FROM raw_packages WHERE EXISTS(SELECT 1 FROM source_targets t WHERE security_id IN(t.security_id,t.source_sid))''')
            con.execute('''CREATE TEMP TABLE candidates(sid VARCHAR,part DATE,pub DATE,last_day DATE,
              ordinary DECIMAL(32,2),parent DECIMAL(32,2),nonordinary DECIMAL(32,2),route VARCHAR,witness VARCHAR)''')
            con.execute('''CREATE TEMP TABLE instrument_versions(sid VARCHAR,part DATE,pub DATE,last_day DATE,
              amt DECIMAL(32,2),route VARCHAR,witness VARCHAR)''')
            native_rows=con.execute('''SELECT DISTINCT t.security_id,t.source_sid,t.report_period,b.disclosed,
              b.instruments,b.preferred,b.perpetual,b.other_child,n.IfCorrect,n.DeclareDate,n.src_member,n.src_start
              FROM source_targets t JOIN frozen_books b ON b.symbol=left(t.source_sid,6) AND b.period=t.report_period
              JOIN native_balance n ON (n.src_member,n.src_start)=(b.a_member,b.a_offset)
              WHERE b.instruments IS NOT NULL AND t.source_sid IS NOT NULL''').fetchall()
            instrument_audit=[]
            for sid,raw_sid,part,first,final,pref,perp,other,flag,declared,member,offset in native_rows:
                observed=[Decimal(str(v)) for v in (pref,perp,other) if v is not None]
                if any(v<0 for v in observed) or sum(observed)>final:
                    windows=[];status='explicit_instrument_child_contradiction'
                else:
                    ev=con.execute('''SELECT event_day::DATE,before_yuan,after_yuan,
                      (AccountingSubjectCode='A003112000' OR nullif(AccountingSubjectCode,'') IS NULL AND
                        (nullif(AccountingSubject,'') IS NULL OR AccountingSubject IN ('其他权益工具','其他权益工具合计','永续债','优先股'))) related,
                      (AccountingSubjectCode='A003112000' AND state_role='A' AND ReportObject='1' AND column_role='closing'
                        AND CorrectionDescription='1' AND link_status IN ('matched_id','matched_composite')
                        AND amount_status='exact') ok FROM events WHERE security_id IN (?,?)
                        AND (stated_period=? OR stated_period IS NULL AND try_cast(CorrectionYear AS INT)=year(?::DATE))''',
                      [sid,raw_sid,part,part]).fetchall()
                    events=[dict(day=d,before=b,after=a,related=bool(rel),ok=bool(ok)) for d,b,a,rel,ok in ev]
                    windows,status=instrument_windows(final,first,flag,declared,events)
                instrument_audit.append(dict(sid=sid,part=str(part),final=str(final),first=str(first),flag=flag,
                  declared=declared,status=status,windows=[dict(pub=str(p),amt=str(v),last_day=str(end)) for p,v,end in windows],
                  member=member,offset=offset))
                for pub,amt,end in windows:
                    con.execute('INSERT INTO instrument_versions VALUES(?,?,?,?,?,?,?)',
                      [sid,part,pub,end,amt,status,f'csmar.FS_Combas.A003112000|{member}@{offset}|{status}|declared={declared or ""}'])
            add_dated_instruments(con)
            # Existing admitted ordinary-equity evidence can be reused on its own dated interval.
            con.execute('''INSERT INTO candidates SELECT DISTINCT t.security_id,p.part,p.pub,p.last_day,p.amt,
              NULL::DECIMAL(32,2),NULL::DECIMAL(32,2),
              'previously_verified_ordinary_equity',p.witness FROM proofs p JOIN source_targets t
              ON p.sid=t.security_id AND p.part=t.report_period JOIN days d ON d.security_id=t.security_id
              AND d.report_period=t.report_period AND d.cohort='book' WHERE p.term='ordinary_book'
              AND p.template=d.kind AND p.template='general_only' AND p.pub<d.trade_date AND (p.last_day IS NULL OR p.last_day>=d.trade_date)''')
            con.execute('''CREATE TEMP TABLE anchors AS SELECT DISTINCT t.security_id sid,t.source_sid,p.part,p.pub,p.amt,
              p.witness,p.doc_id,s.sha,s.url,split_part(p.witness,'|',2) unit,
              least((SELECT min(n.pub) FROM packages n WHERE n.security_id IN(t.security_id,t.source_sid)
                  AND n.part=p.part AND n.pub>p.pub),
                (SELECT min(e.event_day::DATE) FROM events e WHERE e.security_id IN(t.security_id,t.source_sid)
                  AND (e.stated_period=p.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(p.part))
                  AND e.event_day::DATE>p.pub AND (starts_with(e.AccountingSubjectCode,'A0031')
                    OR nullif(e.AccountingSubjectCode,'') IS NULL))) cutoff,
              min(t.lo) lo,max(t.hi) hi
              FROM source_targets t JOIN printed p ON p.sid=t.source_sid AND p.part=t.report_period
              JOIN traces s ON s.id=p.doc_id AND s.sid=p.sid AND s.pub=p.pub AND s.sha=split_part(p.witness,'@',1)
              WHERE t.source_sid IS NOT NULL AND p.term='parent_equity' AND p.part=p.carrier
                AND p.route='printed_current' AND p.template='general_only' AND p.pub>=p.part AND p.pub<t.hi
                AND s.error IS NULL AND s.status='located_fields'
                AND EXISTS(SELECT 1 FROM packages b WHERE b.security_id IN(t.security_id,t.source_sid)
                  AND b.stock_code=t.stock_code AND b.part=p.part AND b.pub=p.pub AND b.copies=1 AND b.if_adjusted=0
                  AND b.balance_check='pass' AND b.parent_equity::DECIMAL(32,2)=p.amt
                  AND b.reported_currency IN ('CNY','unspecified_by_supplier') AND b.reported_unit IN ('元','unspecified_by_supplier')
                  AND b.accounting_standard IN ('PRC_CAS','unspecified_by_supplier'))
              GROUP BY ALL ORDER BY p.doc_id,p.witness''')
            stores=_receipt_stores(reader,pins,filings);attempts=[]
            rows=con.execute('FROM anchors').fetchall();cols=[x[0] for x in con.description]
            cache.mkdir(parents=True,exist_ok=True)
            for number,row in enumerate(rows,1):
                anchor=dict(zip(cols,row));rec=dict(anchor);rec['status']='unresolved_layout';result=None
                key=fingerprint(dict(anchor={k:str(v) for k,v in anchor.items()},parser=parser_key))
                cached=cache/(key+'.json')
                if cached.is_file():rec=read(cached);result=rec.get('result')
                else:
                    try:
                        page=int(anchor['witness'].split('@',1)[1].split('|',1)[0])
                        parent=dict(amt=str(anchor['amt']),unit=anchor['unit'],part=str(anchor['part']),
                                    term='parent_equity',side='current',page=page)
                        path=_source_pdf(reader,stores,anchor['doc_id'],anchor['source_sid'],anchor['pub'],anchor['url'],anchor['sha'])
                        with fitz.open(path) as doc:result=parse_book(doc,parent,anchor['part'])
                        if result:rec.update(status='complete_equity_reconciled',result=result)
                    except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                        rec.update(status='source_or_layout_unresolved',error=type(exc).__name__,detail=str(exc)[:240])
                    json_new(cached,{k:str(v) if isinstance(v,(date,Decimal)) else v for k,v in rec.items()})
                attempts.append(rec)
                if result:
                    witness=anchor['witness']+'|'+result['method']+'|'+result['components']
                    if anchor['sid']!=anchor['source_sid']:witness+='|identity_sha='+OFFICIAL_SHA
                    con.execute('INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?)',
                      [anchor['sid'],anchor['part'],anchor['pub'],anchor['cutoff'],result['ordinary'],anchor['amt'],
                       result['nonordinary'],'printed_complete_ordinary_equity',witness])
                if number%100==0:print(f'Book originals examined {number}/{len(rows)}',flush=True)
            daily_patches(con)
            con.execute('''CREATE TEMP TABLE remaining AS SELECT d.*,CASE WHEN d.security_id<>d.stock_code
              AND NOT EXISTS(SELECT 1 FROM source_targets t WHERE t.security_id=d.security_id AND t.source_sid IS NOT NULL)
              THEN 'identity_bridge_not_available' WHEN d.kind<>'general_only' THEN 'financial_template_ordinary_equity_not_verified'
              WHEN EXISTS(SELECT 1 FROM hits h WHERE (h.month_key,h.ord)=(d.month_key,d.ord)) THEN 'competing_ordinary_equity_versions'
              WHEN EXISTS(SELECT 1 FROM instrument_versions v WHERE v.sid=d.security_id AND v.part=d.report_period)
                AND NOT EXISTS(SELECT 1 FROM instrument_versions v WHERE v.sid=d.security_id AND v.part=d.report_period
                  AND v.pub<d.trade_date AND (v.last_day IS NULL OR v.last_day>=d.trade_date))
                THEN 'explicit_nonordinary_edition_outside_signal_window'
              WHEN NOT EXISTS(SELECT 1 FROM anchors a WHERE a.sid=d.security_id AND a.part=d.report_period)
              THEN 'no_current_equity_anchor_with_matching_historical_package'
              WHEN EXISTS(SELECT 1 FROM candidates c WHERE c.sid=d.security_id AND c.part=d.report_period AND c.pub<d.trade_date
                AND (c.last_day IS NULL OR c.last_day>=d.trade_date)) THEN 'parent_version_or_component_scope_mismatch'
              ELSE 'printed_section_or_dated_version_unresolved' END remaining_reason
              FROM days d WHERE d.cohort='book' AND NOT EXISTS(SELECT 1 FROM approved a
                WHERE (a.month_key,a.ord)=(d.month_key,d.ord))''')
            con.execute('''CREATE TEMP TABLE report_cases AS SELECT security_id,report_period,source_state_day,
              first_disclosure,parent_equity_end_cny,remaining_reason,
              count(*) AS days,count_if(price_volume_valid) eligible_days,min(trade_date) first_day,max(trade_date) last_day
              FROM remaining GROUP BY 1,2,3,4,5,6 ORDER BY 1,2,3,4,5,6''')
            outputs={name:out/(name+'.parquet') for name in ('approved','remaining','report_cases','candidates','anchors','instrument_versions')}
            for name,path in outputs.items():save(con,'FROM '+name+' ORDER BY ALL',path)
            path=out/'original_review.json';json_new(path,[{k:str(v) if isinstance(v,(date,Decimal)) else v for k,v in a.items()} for a in attempts]);outputs['original_review']=path
            path=out/'instrument_review.json';json_new(path,instrument_audit);outputs['instrument_review']=path
            counts={name:con.execute('SELECT count(*) FROM '+name).fetchall()[0][0] for name in ('approved','remaining','report_cases','candidates','anchors')}
            counts['eligible_added']=con.execute('SELECT count(*) FROM approved a JOIN days d USING(month_key,ord) WHERE d.price_volume_valid').fetchall()[0][0]
            counts['negative_book_days']=con.execute('SELECT count(*) FROM approved WHERE new_value<0').fetchall()[0][0]
            counts['requests']=0
            return outputs,counts
    with exclusive_file_lock(settings.state/'target_recovery_v1-book.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
