"""Recover named ordinary-statement amounts for the two frozen revenue cohorts."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
import inspect
import re

import duckdb

from .annual_recovery_companions import ROLES, REPORT, _sources
from .annual_recovery_queue import RELEASE as ANNUAL
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact, PREFIX
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_equity_bridge import _receipt_stores
from .ml_complete_filings import quarter_end
from .ml_complete_print import period_columns, SCALE
from .ml_complete_queue import RELEASE as V9, bind_ref, read
from .ml_disclosure_evidence import public_rows
from .ml_disclosure_queue import V4
from .profit_pilot_structured import _version_gates
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save

PDF_COLS=dict(sid='VARCHAR',part='DATE',term='VARCHAR',pub='DATE',amt='DECIMAL(32,2)',carrier='DATE',
              doc_id='VARCHAR',sha='VARCHAR',url='VARCHAR',witness='VARCHAR',received='VARCHAR',origin='VARCHAR')
PHYSICAL='printed_target_named_statement'
MISSING_BAL='printed_target_prior_income_physical_pair'
IPO='printed_target_ipo_dated_columns'


def target_fields(c):
    slots=','.join(f"('{k}','{t}','{f}',d.{f})" for k,(t,f) in ROLES.items())
    c.execute(f"""CREATE TEMP TABLE rows_needed AS SELECT d.month_key,d.ord,d.security_id sid,d.stock_code,d.trade_date,
        d.report_period,d.first_disclosure::DATE clock,d.source_state_day AS tick,d.kind AS template,d.cohort,d.price_volume_valid,
        x.role,x.term,x.field,CASE WHEN ends_with(x.role,'_py') THEN last_day(d.report_period-INTERVAL '1 year')
        ELSE d.report_period END part FROM days d CROSS JOIN LATERAL(VALUES {slots}) x(role,term,field,amt)
        WHERE d.cohort IN ('revenue','profit_revenue') AND x.amt IS NULL AND (d.cohort='profit_revenue' OR x.term='revenue')
        AND d.report_age_days BETWEEN 0 AND 250 AND d.first_disclosure<d.trade_date::DATE;
        CREATE TEMP TABLE need AS SELECT sid,report_period,template,role,term,field,part,min(trade_date)::DATE lo,
        max(trade_date)::DATE hi,count(*) AS days,count_if(price_volume_valid) eligible_days FROM rows_needed GROUP BY ALL;
        CREATE TEMP TABLE scope AS SELECT DISTINCT sid,report_period FROM need""")


def raw_editions(c):
    c.execute("""CREATE TEMP TABLE version_rows AS SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,
        if_adjusted adj,version_id,retrieved_at::VARCHAR received,balance_check,revenue::DECIMAL(32,2) revenue,
        net_profit::DECIMAL(32,2) profit,parent_profit::DECIMAL(32,2) parent,
        total_assets::DECIMAL(32,2) assets,parent_equity::DECIMAL(32,2) equity,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
        (stock_code=security_id AND same_day_contents=1 AND reported_unit IN ('元','unspecified_by_supplier')
        AND reported_currency IN ('CNY','unspecified_by_supplier') AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
        AND statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE aligned
        FROM structured_versions_source WHERE security_id IN (SELECT sid FROM scope);
        CREATE TEMP TABLE carrier_native AS SELECT Stkcd sid,Accper::DATE part,B001101000::DECIMAL(32,2) revenue,
        B002000000::DECIMAL(32,2) profit,B002000101::DECIMAL(32,2) parent,src_member,src_start
        FROM cinc WHERE Typrep='A' AND Stkcd IN(SELECT left(sid,6) FROM scope)
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")


def _offer_table(lines,parts):
    """Read a separately labelled consolidated summary or financial statement, with physical column order."""
    sections={'资产负债表':'balance','利润表':'income'}
    units=re.compile(r'单位[:：]?(?:人民币)?(百万元|万元|千元|元)')
    amounts=re.compile(r'-?\d[\d,]*(?:\.\d+)?')
    titles=re.compile(r'(?:[一二三四五六七八九十0-9、.()]+)?(?:最近(?:三|两)年(?:及一期)?(?:的)?)?合并(资产负债表|利润表)(?:主要数据|摘要|主要项目|数据)?')
    mapped={'资产总计':'assets','总资产':'assets','资产总额':'assets','归属于母公司所有者权益合计':'parent_equity',
            '归属于母公司股东权益合计':'parent_equity','归属于母公司所有者权益':'parent_equity',
            '归属于母公司股东权益':'parent_equity','营业收入':'revenue','其中:营业收入':'revenue'}
    result=[]
    for i,line in enumerate(lines):
        title=titles.fullmatch(compact(line))
        if not title:continue
        stop=next((n for n in range(i+1,len(lines)) if re.search('(?:母公司|合并)(?:资产负债表|利润表|现金流量表)',
                    compact(lines[n]))),len(lines))
        section=lines[i+1:stop]
        header=section[:9];unit=units.findall(compact(''.join(header)))
        table=sections[title[1]]
        cols=period_columns(header,table)
        if not cols and table=='balance':
            # A split year/day header is valid only if each year lies inside the corresponding
            # date column, in the same x order. Use character positions from sorted PDF layout.
            for j,yr in enumerate(header):
                years=list(re.finditer(r'(20\d\d)\s*年',yr))
                if len(years)<2 or re.search(r'\d\s*月',yr):continue
                for row in header[j+1:j+4]:
                    ends=list(re.finditer(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日',row))
                    if len(ends)!=len(years) or any(abs(x.start()-y.start())>7 for x,y in zip(ends,years)):continue
                    try:
                        days=tuple(date(int(y[1]),int(x[1]),int(x[2])) for y,x in zip(years,ends))
                    except ValueError:
                        continue
                    if len(set(days))==len(days) and all((d.month,d.day) in ((3,31),(6,30),(9,30),(12,31)) for d in days):
                        cols=days;break
                if cols:break
        if len(set(unit))!=1 or not cols:continue
        for line in section:
            match=re.fullmatch(r'(.+?)\s+(-?[\d,]+(?:\.\d+)?(?:\s+-?[\d,]+(?:\.\d+)?)+)',line.strip())
            if not match:continue
            subject=PREFIX.sub('',compact(match[1]))
            term=mapped.get(subject)
            if not term or (term=='revenue')!=(table=='income'):continue
            nums=amounts.findall(match[2])
            if len(nums)!=len(cols):continue
            for day,val in zip(cols,nums):
                if (str(day),term) in parts:
                    result.append((day,term,Decimal(val.replace(',',''))*SCALE[unit[0]],max(cols),unit[0]))
    return result


def _scan_offer(job):
    import fitz
    from .annual_recovery_profit import CAS,CNY,_identity_page
    from .financial_filing_subjects import signature
    sid,day,did,sha,url,path,received,parts,short_names=job
    parts=set(parts)
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    fitz.TOOLS.mupdf_warnings()
    with fitz.open(path) as doc:
        first=[doc[n].get_text() for n in range(min(12,len(doc)))]
        names,codes=signature(doc)
        identity=bool(codes==[sid[:6]] or _identity_page(doc,[compact(z) for z in first],sid))
        if not identity and not codes and len(names)==1:
            name=names[0]
            # The dated issuer-specific exchange listing, exact full cover name and explicitly
            # labelled Chinese issuer profile identify the same publishing entity.
            identity=any(re.search(r'(?:发行人(?:中文名称|全称|名称)?|公司(?:中文名称|名称)|中文名称)[:：]?'+re.escape(name),
                        compact(doc[n].get_text(sort=True))) for n in range(min(len(doc),65)))
        if not identity:return [],'issuer_not_verified'
        # Quarter-end totals in a prospectus often occur in a short table near the start,
        # and income statements are separately named. Inspect all pages including annexes.
        texts=first+[doc[n].get_text() for n in range(len(first),len(doc))]
        bodies=[compact(t) for t in texts]
        cas=next((n for n,b in enumerate(bodies,1) if CAS.search(b)),None)
        cny=next((n for n,b in enumerate(bodies,1) if CNY.search(b) or re.search(
            '元[、/,]万元(?:[、/,]亿元)?(?:指|系指|分别指)人民币元[、/,](?:人民币)?万元',b)),None)
        if not cas or not cny or any(re.search('本(?:公司|集团|合并)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',b) for b in bodies):
            return [],'basis_or_currency_unverified'
        rows=[]
        for n,b in enumerate(bodies):
            if '合并资产负债表' not in b and '合并利润表' not in b:continue
            lines=[l for q in range(n,min(n+4,len(doc))) for l in doc[q].get_text(sort=True).splitlines() if l.strip()]
            for part,term,amount,carrier,unit in _offer_table(lines,parts):
                if carrier>day:continue
                wit=f'{sha}@header{n+1}-end{min(n+4,len(doc))}|{unit}|consolidated|{part}|CAS@{cas}|CNY@{cny}|{url}'
                rows.append((sid,part,term,day,amount,carrier,did,sha,url,wit,received,'offering'))
        if re.search('cannot find object in xref|cannot find startxref|broken document|object .* was not found',fitz.TOOLS.mupdf_warnings(),re.I):
            return [],'unreadable_original'
        return rows,'located' if rows else 'required_dated_column_unlocated'


def read_originals(c,reader,pins,filing):
    stores=_receipt_stores(reader,pins,filing)
    dirs=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    requests=defaultdict(list)
    for r in c.execute('SELECT sid,report_period,part,term,hi FROM need').fetchall():
        requests[r[0]].append(r[1:])
    short_names=defaultdict(set)
    for sid,name in c.execute("SELECT DISTINCT Stkcd,ShortName FROM cinc WHERE Typrep='A' AND Stkcd IN(SELECT left(sid,6) FROM scope)").fetchall():
        if name:short_names[sid].add(str(name))
    hashes={did:sha for did,sha in c.execute('SELECT DISTINCT id,sha FROM traces WHERE sha IS NOT NULL AND sid IN(SELECT sid FROM scope)').fetchall()}
    jobs=[];pages=[];audit=[];seen=set()
    for it in dirs:
        sid=it.get('symbol'); url=it.get('url')
        if sid not in requests or not url or not date_evidence(it):continue
        day=date.fromisoformat(it['announced_on']);main=quarter_end(it.get('quarter'))
        offer=it.get('offering') in ('formal_issuance','published_prospectus_intent','financial_review_attachment')
        if not offer and (not main or it['kind'] not in ('report','corrected_report') or REPORT.search(it.get('title',''))):continue
        wanted={(str(part),term) for report,part,term,hi in requests[sid] if part<=day<hi and (offer or main in (report,part))}
        if not wanted:continue
        did=fingerprint([sid,str(day),url])
        if did in seen:continue
        seen.add(did)
        rec=None
        for folder in stores:
            fp=folder/'receipts'/did[:2]/(did+'.json')
            if fp.is_file():
                row=read(fp)
                if row.get('document') and (row['sid'],row['pub'],row['url'],row['document']['sha256'])==(
                        sid,str(day),url,hashes.get(did)):
                    rec=row;break
        source=rec.get('document') if rec else None
        received=rec.get('received') if rec else None
        if not source and offer:
            side=reader.settings.raw/'official_filings'/'ml_complete_v9'/'pdf_by_url'/did[:2]/(did+'.json')
            if side.exists():
                sc=read(side)
                if sc['url']==url and sc.get('document') and (did not in hashes or sc['document']['sha256']==hashes[did]):
                    source=sc['document'];received=sc.get('received')
        if not source or not received:
            audit.append((sid,did,url,day,offer,'no_cache_or_receipt'));continue
        path=reader.file(source);sha=source['sha256']
        located=set()
        for v in (rec or {}).get('cells',[]):
            part=v.get('part');term=v.get('term')
            # Include the carrier's current revenue as independent column evidence for its companion.
            if (part,term) not in wanted and not (term=='revenue' and main and part==str(main)):continue
            if term not in ('revenue','assets','parent_equity') or v.get('scope')!='consolidated':continue
            side=v.get('side');period=date.fromisoformat(part)
            if main and (side=='current' and period!=main or side=='comparative' and period!=
                 (main.replace(year=main.year-1) if term=='revenue' else date(main.year-1,12,31))):continue
            carrier=date.fromisoformat(v['carrier_period']) if v.get('carrier_period') else main
            if not carrier or carrier>day or period>carrier or side not in ('current','comparative','dated_annex'):continue
            unit=v.get('unit');pg=v.get('page')
            if unit not in SCALE or not pg or v.get('period_basis')!=('ytd' if term=='revenue' else 'instant'):continue
            wit=f'{sha}@{pg}|{unit}|consolidated|{side}|{part}|{v.get("basis")}|{url}'
            pages.append((sid,period,term,day,Decimal(v['amt']),carrier,did,sha,url,wit,received,
                          'offering' if offer else 'periodic'))
            located.add((part,term))
        if offer and wanted-located:
            jobs.append((sid,day,did,sha,url,str(path),received,sorted(wanted-located),sorted(short_names[sid[:6]])))
        audit.append((sid,did,url,day,offer,'located_receipt' if located else 'no_requested_receipt_cell'))
    print('Target original receipts',len(audit),'IPO column checks',len(jobs),flush=True)
    if jobs:
        with ProcessPoolExecutor(max_workers=3) as pool:
            for i,(job,(items,status)) in enumerate(zip(jobs,pool.map(_scan_offer,jobs,chunksize=1)),1):
                pages.extend(items);audit.append((job[0],job[2],job[4],job[1],True,status))
                if i%200==0:print('IPO documents',i,'/',len(jobs),flush=True)
    public_rows(c,pages,'printed',PDF_COLS)
    public_rows(c,audit,'original_audit',dict(sid='VARCHAR',doc_id='VARCHAR',url='VARCHAR',pub='DATE',offering='BOOLEAN',status='VARCHAR'))

def publish_originals(settings,queue_ref):
    reader=PublicationReader(settings);pins=read(V9);queue=reader.json(queue_ref)
    deps=dict(queue=queue_ref,filings=pins['filings'],directory=pins['directory'],evidence=pins['evidence'],
        engine=fingerprint([inspect.getsource(f) for f in (target_fields,read_originals,_offer_table,_scan_offer,publish_originals)]),
        shared_rules={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('annual_recovery_companions','ml_complete_print',
            'annual_recovery_profit','ml_complete_equity_bridge','financial_filing_campaign','financial_filing_subjects')})
    folder=settings.reports/'target_recovery_v1'/'revenue_originals'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'700MB','temp_directory':str(out/'scratch')}) as c:
            bind_ref(c,reader,'days',queue['outputs']['days'])
            target_fields(c);filing=_sources(c,reader,pins)
            read_originals(c,reader,pins,filing)
            paths={t:out/(t+'.parquet') for t in ('printed','original_audit')}
            for t,path in paths.items():save(c,'FROM '+t+' ORDER BY ALL',path)
            return paths,{t:c.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in paths}
    with exclusive_file_lock(settings.state/'target_recovery_revenue_originals.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')

def _load_growth(c,reader):
    hist=reader.json(read(V4)['history']);cat=reader.json(hist['dependencies']['catalog'])
    fields={f['id']:f for f in reader.json(cat['outputs']['fields'])}
    specs={'F080603A':'ABS资产总计上年同期期末值','F081603B':'ABS营业收入上年同期金额'}
    for code,formula in specs.items():
        fi=fields['csmar.FI_T8.'+code]
        if len(fi['source_definitions'])!=1 or formula not in next(iter(fi['source_definitions'].values()))['definition']:
            raise ValueError('Unknown comparison formula '+code)
    wide=reader.json(cat['dependencies']['wide'])
    bind(c,'fi8',[reader.file(i['parquet']) for i in wide['parts']['FI_T8'].values()])
    c.execute("""CREATE TEMP TABLE growth AS SELECT Stkcd sid,Accper::DATE part,F080603A::DOUBLE asset_change,
        F081603B::DOUBLE revenue_change,src_member,src_start FROM fi8 WHERE Typrep='A' AND Source='0'
        AND Stkcd IN(SELECT left(sid,6) FROM scope) QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")


def nominate(c):
    c.execute("""CREATE TEMP TABLE ipo_pairs AS SELECT DISTINCT n.sid,n.report_period,n.role,n.field,n.part,n.term,
        n.template,n.hi,z.pub,z.assets,z.equity,o.pub first_pub,d.member,z.version_id prior_version,
        u.version_id carrier_version,x.src_member,x.src_start,greatest(o.received,z.received,u.received) received
        FROM need n JOIN structured_dates d ON (d.symbol,d.period)=(left(n.sid,6),n.part) AND starts_with(d.member,'IPO|')
        JOIN version_rows o ON (o.sid,o.part,o.pub)=(n.sid,n.part,d.pub) AND contains(d.member,o.version_id)
        JOIN main_clocks m ON (m.symbol,m.period)=(d.symbol,n.report_period)
        JOIN version_rows z ON (z.sid,z.part,z.pub)=(n.sid,n.part,m.pub) AND z.adj=1 AND z.copies=1 AND z.aligned
        JOIN version_rows u ON (u.sid,u.part,u.pub)=(n.sid,n.report_period,z.pub) AND u.adj=0 AND u.copies=1 AND u.aligned
        JOIN native x ON (x.sid,x.part,x.term,x.amt)=(m.symbol,m.period,'assets',u.assets)
        JOIN native y ON (y.sid,y.part,y.term,y.amt)=(m.symbol,m.period,'parent_equity',u.equity)
        WHERE n.template='general_only' AND n.role IN ('assets_py','equity_py') AND z.pub<n.hi AND o.pub<z.pub
          AND o.adj=0 AND o.copies=1 AND o.aligned AND o.balance_check='pass' AND z.balance_check='pass' AND u.balance_check='pass'
          AND (o.assets,o.equity)=(z.assets,z.equity) AND o.assets IS NOT NULL AND o.equity IS NOT NULL""")
    c.execute(f"""CREATE TEMP TABLE proposals AS
        SELECT DISTINCT n.sid,n.report_period,n.role,n.field,a.part,a.term,a.pub,a.amt,a.carrier,n.template,
        NULL::VARCHAR AS entity,CASE WHEN a.origin='offering' THEN '{IPO}' ELSE '{PHYSICAL}' END route,
        concat_ws('|',a.witness,'source='||coalesce(p.version_id,x.src_member||'@'||x.src_start::VARCHAR,'signed_offering')) witness,
        greatest(a.received,p.received) received,n.hi cutoff
        FROM need n JOIN printed a ON (n.sid,n.part,n.term)=(a.sid,a.part,a.term) AND a.pub<n.hi
        LEFT JOIN editions p ON (p.sid,p.part,p.term,p.pub,p.amt)=(a.sid,a.part,a.term,a.pub,a.amt) AND p.clean
          AND p.adj=CASE WHEN a.carrier=a.part THEN 0 ELSE 1 END
        LEFT JOIN native x ON (x.sid,x.part,x.term,x.amt)=(left(a.sid,6),a.part,a.term,a.amt)
        WHERE n.template='general_only' AND a.pub>=a.carrier AND a.carrier>=a.part
          AND (a.origin='offering' OR a.carrier IN (n.part,n.report_period)) AND
          (p.version_id IS NOT NULL OR x.amt IS NOT NULL OR a.origin='offering')""")
    c.execute(f"""INSERT INTO proposals SELECT DISTINCT n.sid,n.report_period,n.role,n.field,p.part,'revenue',p.pub,p.amt,p.carrier,n.template,NULL,
        '{MISSING_BAL}',concat_ws('|',p.witness,'current='||y.witness,'prior_package='||e.version_id,
        'current_package='||u.version_id,'current_FS_Comins='||x.src_member||'@'||x.src_start::VARCHAR),
        greatest(e.received,u.received,p.received),n.hi
        FROM need n JOIN printed p ON (p.sid,p.part,p.term,p.carrier)=(n.sid,n.part,'revenue',n.report_period)
        JOIN printed y ON (y.sid,y.doc_id,y.sha,y.part,y.carrier,y.pub,y.term)=(p.sid,p.doc_id,p.sha,p.carrier,p.carrier,p.pub,p.term)
        JOIN version_rows e ON (e.sid,e.part,e.pub,e.revenue)=(p.sid,p.part,p.pub,p.amt)
        JOIN version_rows u ON (u.sid,u.part,u.pub,u.revenue)=(y.sid,y.part,y.pub,y.amt)
        JOIN carrier_native x ON x.sid=left(n.sid,6) AND x.part=n.report_period
            AND (x.revenue,x.profit,x.parent)=(u.revenue,u.profit,u.parent)
        WHERE n.role='income_py' AND n.template='general_only' AND p.origin='periodic' AND y.origin='periodic'
          AND e.adj=1 AND e.copies=1 AND e.aligned AND e.balance_check='missing'
          AND u.adj=0 AND u.copies=1 AND u.aligned AND u.balance_check='pass' AND p.pub<n.hi
          AND EXISTS(SELECT 1 FROM main_clocks m WHERE m.symbol=left(n.sid,6) AND m.period=p.carrier AND m.pub=p.pub)""")
    c.execute("""INSERT INTO proposals SELECT DISTINCT n.sid,n.report_period,n.role,n.field,n.part,n.term,d.pub,e.amt,n.part,n.template,NULL,
          'target_verified_offering_package',concat_ws('|',d.member,'edition='||e.version_id),e.received,n.hi
        FROM need n JOIN structured_dates d ON (d.symbol,d.period)=(left(n.sid,6),n.part) AND starts_with(d.member,'IPO|')
        JOIN editions e ON (e.sid,e.part,e.term,e.pub)=(n.sid,n.part,n.term,d.pub) AND e.clean AND e.adj=0 AND e.amt IS NOT NULL
        WHERE n.template='general_only' AND d.pub<n.hi AND contains(d.member,e.version_id)""")
    c.execute("""INSERT INTO proposals SELECT n.sid,n.report_period,n.role,n.field,n.part,n.term,n.pub,
          CASE n.term WHEN 'assets' THEN n.assets ELSE n.equity END,n.report_period,n.template,NULL,
          'target_reconfirmed_ipo_pair',concat_ws('|',n.member,'IPO_assets='||n.assets::VARCHAR,'IPO_parent_equity='||n.equity::VARCHAR,
            'prior_edition='||n.prior_version,'carrier_edition='||n.carrier_version,'carrier_FS_Combas='||n.src_member||'@'||n.src_start::VARCHAR),
          n.received,n.hi FROM ipo_pairs n
        WHERE NOT EXISTS (SELECT 1 FROM version_rows j WHERE (j.sid,j.part)=(n.sid,n.part) AND
            (j.pub IS NULL OR j.pub BETWEEN n.first_pub AND n.pub AND (j.copies<>1 OR NOT j.aligned OR j.balance_check<>'pass'
                OR (j.assets,j.equity) IS DISTINCT FROM (n.assets,n.equity))))
          AND NOT EXISTS (SELECT 1 FROM structured_decisions old WHERE (old.sid,old.part)=(n.sid,n.part)
            AND old.term IN('assets','parent_equity') AND old.pub BETWEEN n.first_pub AND n.pub
            AND (old.amt IS DISTINCT FROM CASE old.term WHEN 'assets' THEN n.assets ELSE n.equity END OR
            old.decision IN ('same_day_disagreement','known_issuer_conflict','accounting_basis_guard','comparative_scope_change','undated_revision')))
          AND NOT EXISTS (SELECT 1 FROM structured_events g WHERE g.security_id=n.sid AND
            (g.stated_period=n.part OR g.stated_period IS NULL AND try_cast(g.CorrectionYear AS INT)=year(n.part))
            AND (g.event_day IS NULL OR g.event_day BETWEEN n.first_pub AND n.pub)
            AND (nullif(g.AccountingSubjectCode,'') IS NULL OR g.AccountingSubjectCode IN('A001000000','A003100000')))""")
    c.execute("""INSERT INTO proposals SELECT DISTINCT n.sid,n.report_period,n.role,n.field,n.part,n.term,m.pub,e.amt,n.report_period,n.template,NULL,
        'target_dated_comparative_asset_growth',concat_ws('|',m.symbol||'@'||m.pub::VARCHAR,'prior='||e.version_id,
        'current='||u.version_id,'FS_Combas='||x.src_member||'@'||x.src_start::VARCHAR,
        'FI_T8='||g.src_member||'@'||g.src_start::VARCHAR),greatest(e.received,u.received),n.hi
        FROM need n JOIN main_clocks m ON (m.symbol,m.period)=(left(n.sid,6),n.report_period)
        JOIN editions e ON (e.sid,e.part,e.term,e.pub)=(n.sid,n.part,n.term,m.pub) AND e.adj=1 AND e.clean AND e.amt>0
        JOIN editions u ON (u.sid,u.part,u.term,u.pub)=(n.sid,n.report_period,n.term,m.pub) AND u.adj=0 AND u.clean
        JOIN native x ON (x.sid,x.part,x.term,x.amt)=(m.symbol,m.period,n.term,u.amt)
        JOIN growth g ON (g.sid,g.part)=(m.symbol,m.period) AND abs((u.amt-e.amt)/abs(e.amt)-g.asset_change)<=0.00000051
        WHERE n.template='general_only' AND n.role='assets_py' AND m.pub<n.hi;
        CREATE TEMP TABLE structured_candidates AS SELECT sid,part,term,pub,amt,carrier,template,entity,route,witness,
        received,max(cutoff) cutoff FROM proposals WHERE pub>=carrier AND carrier>=part GROUP BY ALL""")


def review_intervals(c,reader,pins):
    _version_gates(c,reader,pins)
    # A missing balance equation is unrelated to the physically verified income row. Permit
    # only the identical, unique version and same two signed columns; preserve every other V9 gate.
    c.execute(f"""CREATE TEMP TABLE reviewed_missing AS SELECT d.* FROM decisions d
        WHERE d.route='{MISSING_BAL}' AND d.decision='panda_version_conflict'
        AND NOT EXISTS(SELECT 1 FROM observations9 o WHERE (o.sid,o.part,o.term)=(d.sid,d.part,d.term) AND o.pub IS NULL)
        AND NOT EXISTS(SELECT 1 FROM candidates p WHERE (p.sid,p.part,p.term,p.pub,p.template)=
            (d.sid,d.part,d.term,d.pub,d.template) AND p.amt IS DISTINCT FROM d.amt)
        AND EXISTS(SELECT 1 FROM observations9 o JOIN version_rows v ON (v.sid,v.part,v.pub,v.version_id)=(o.sid,o.part,o.pub,o.version_id)
            WHERE (o.sid,o.part,o.term,o.pub,o.amt)=(d.sid,d.part,d.term,d.pub,d.amt)
            AND o.copies=1 AND o.balance_check='missing' AND v.adj=1 AND v.aligned)
        AND NOT EXISTS(SELECT 1 FROM bounds b WHERE (b.sid,b.part,b.term)=(d.sid,d.part,d.term) AND b.pub IS NULL)
        AND NOT EXISTS(SELECT 1 FROM guards g JOIN mapping9 m ON m.field=g.field WHERE (m.term,g.security_id)=(d.term,d.sid)
            AND g.report_period=year(d.part)::VARCHAR||'q'||quarter(d.part)::VARCHAR AND g.day=d.pub AND nullif(g.field_guard,'') IS NOT NULL)
        AND NOT EXISTS(SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term)=(d.sid,d.part,d.term) AND f.starts=d.pub+1
            AND (f.route='same_day_amount_conflict' OR f.amount IS NOT NULL AND f.amount<>d.amt))
        AND NOT EXISTS(SELECT 1 FROM journal j JOIN mapping9 m ON m.field=j.field WHERE (m.term,j.security_id)=(d.term,d.sid)
            AND j.report_period=year(d.part)::VARCHAR||'q'||quarter(d.part)::VARCHAR AND j.disclosure_date=d.pub
            AND (j.status<>'valid' OR j.value IS DISTINCT FROM d.amt))
        AND NOT EXISTS(SELECT 1 FROM events e JOIN mapping9 m ON m.term=d.term WHERE e.security_id=d.sid AND
            (e.stated_period=d.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(d.part))
            AND (e.event_day IS NULL OR e.event_day=d.pub) AND (e.AccountingSubjectCode=m.code OR nullif(e.AccountingSubjectCode,'') IS NULL))
        AND NOT EXISTS(SELECT 1 FROM scope_events g WHERE g.security_id=d.sid AND g.pub<=d.pub AND (g.part=d.part OR g.review_period=d.carrier)
            AND g.scope_change);
        CREATE TEMP TABLE approved_intervals AS SELECT p.* FROM proofs p
        UNION ALL SELECT old.* FROM v9_proof old WHERE old.template='general_only' AND
            EXISTS(SELECT 1 FROM need n WHERE (n.sid,n.part,n.term,n.template)=(old.sid,old.part,old.term,old.template)
                AND old.pub<n.hi AND (old.last_day IS NULL OR old.last_day>=n.lo))
            AND NOT EXISTS(SELECT 1 FROM target t WHERE (t.sid,t.part,t.term)=(old.sid,old.part,old.term))
        UNION ALL SELECT sid,part,term,pub,amt,carrier,template,entity,route,witness,received,
            least(cutoff,(SELECT min(b.pub) FROM bounds b WHERE (b.sid,b.part,b.term)=(d.sid,d.part,d.term) AND b.pub>d.pub),
            (SELECT min(o.pub) FROM observations9 o WHERE (o.sid,o.part,o.term)=(d.sid,d.part,d.term) AND o.pub>d.pub
              AND (o.copies<>1 OR o.amt IS DISTINCT FROM d.amt OR o.balance_check<>'pass')),
            (SELECT min(o.pub) FROM decisions o WHERE (o.sid,o.part,o.term,o.template)=(d.sid,d.part,d.term,d.template) AND o.pub>d.pub),
            (SELECT min(n.pub) FROM notices n WHERE n.Symbol=left(d.sid,6) AND n.yr=year(d.carrier) AND n.pub>d.pub),
            (SELECT min(g.pub) FROM scope_events g WHERE g.security_id=d.sid AND g.pub>d.pub AND (g.part=d.part OR g.review_period=d.carrier) AND g.scope_change),
            (SELECT min(g.pub) FROM new_revisions g WHERE g.sid=d.sid AND g.part=d.carrier AND g.pub>d.pub)) last_day
            FROM reviewed_missing d""")
    # Keep original-only candidates in their previously approved frozen intervals, then
    # apply actual V4 role compatibility and accepted share/issuer scope before projection.
    h=reader.json(read(V4)['periods']);bind_ref(c,reader,'pieces',h['outputs']['components'])
    from .ml_disclosure_queue import V6
    bind_ref(c,reader,'assessment',reader.json(read(V6)['versions'])['outputs']['assessment'])
    c.execute("""CREATE TEMP TABLE candidate_days AS SELECT k.*,p.pub,p.last_day,p.amt new_value,p.route,p.witness,
        p.carrier,p.received FROM rows_needed k JOIN approved_intervals p ON (k.sid,k.part,k.term,k.template)=(p.sid,p.part,p.term,p.template)
        AND p.pub<k.trade_date::DATE AND (p.last_day IS NULL OR p.last_day>=k.trade_date::DATE)
        WHERE k.template='general_only' AND k.sid=k.stock_code AND (EXISTS(SELECT 1 FROM proposals n
          WHERE (n.sid,n.report_period,n.role,n.part,n.pub,n.amt,n.carrier,n.route,n.witness)=
            (k.sid,k.report_period,k.role,p.part,p.pub,p.amt,p.carrier,p.route,p.witness))
          OR EXISTS(SELECT 1 FROM v9_proof old WHERE (old.sid,old.part,old.term,old.pub,old.route,old.witness,old.amt)=
            (p.sid,p.part,p.term,p.pub,p.route,p.witness,p.amt) AND (old.last_day IS NULL OR old.last_day>=k.trade_date::DATE)
            AND p.carrier IN(k.report_period,k.part)))
        AND NOT EXISTS(SELECT 1 FROM pieces z WHERE (z.security_id,z.period,z.role,z.tick)=(k.sid,k.report_period,k.role,k.tick)
          AND (z.compatible IS DISTINCT FROM TRUE OR z.amount IS NOT NULL AND abs(z.amount-p.amt)>=.005 AND (p.pub<=z.pub OR z.pub IS NULL)
            OR z.route='same_day_amount_conflict' AND p.pub<z.starts OR z.route='version_expired' AND p.pub+1<z.starts))
        AND NOT EXISTS(SELECT 1 FROM assessment v WHERE v.security_id=k.sid AND v.part IN(k.part,k.report_period)
            AND v.first_day<k.trade_date::DATE AND v.initial_decision='two_accounting_bases')
        AND NOT EXISTS(SELECT 1 FROM scope_events g WHERE g.security_id=k.sid AND g.pub<k.trade_date::DATE AND g.scope_change
            AND (g.part=k.part OR g.review_period=k.report_period));
        CREATE TEMP TABLE approved AS SELECT month_key,ord,sid security_id,stock_code,trade_date,report_period,field,new_value,
            pub,last_day,route,witness,role,term,part,carrier,template,received,cohort,price_volume_valid FROM candidate_days
            QUALIFY count(DISTINCT new_value) OVER(PARTITION BY month_key,ord,field)=1 AND
            row_number() OVER(PARTITION BY month_key,ord,field ORDER BY pub DESC,route,witness)=1""")

def _notice_scope(bodies,sid):
    """Issuer statements qualify only if the actual policy is a pure presentation change."""
    text=''.join(bodies)
    if not bodies or not re.search('(?:证券|股票|公司)代码:'+sid[:6]+r'(?!\d)',bodies[0]) or '会计政策变更' not in bodies[0]:
        return False,'issuer_or_notice_unverified',None
    if '递延所得税' in text:
        return False,'deferred_tax_or_retained_earnings_quarter_unresolved',None
    if '数据资源' in text:
        return False,'several_policies_quarter_scope_unresolved',None
    if '新收入准则' in text:
        return False,'revenue_standard_opening_and_later_amounts_unresolved',None
    if '新租赁准则' in text and not re.search('公司无租赁业务.{0,15}新租赁准则对公司不产生影响',text):
        return False,'lease_standard_endpoints_unresolved',None
    for n,b in enumerate(bodies,1):
        if ('保证类质量保证' in b or '运输成本' in b) and '销售费用' in b and '营业成本' in b and (
                re.search(r'(?:从|自)[“"]?销售费用[”"]?.{0,12}(?:分类|调整|变更).{0,5}[“"]?营业成本',b)
                or '运输成本在“营业成本”项目中列示' in b):
            return True,'expense_or_cash_flow_presentation_only',n
    return False,'no_exclusive_reclassification_evidence',None


def publish_endpoint_notices(settings,queue_ref):
    from .target_recovery_acquisition import acquire
    import fitz
    reader=PublicationReader(settings);pins=read(V9)
    queue=reader.json(queue_ref);hist=reader.json(read(V4)['history'])
    cat=reader.json(hist['dependencies']['catalog']);wide=reader.json(cat['dependencies']['wide'])
    deps=dict(queue=queue_ref,history=read(V4)['history'],evidence=pins['evidence'],
              source=fingerprint([inspect.getsource(f) for f in (_notice_scope,publish_endpoint_notices)]))
    folder=settings.reports/'target_recovery_v1'/'endpoint_notices'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'720MB'}) as c:
            bind_ref(c,reader,'days',queue['outputs']['days'])
            target_fields(c);_sources(c,reader,pins)
            bind(c,'an',[reader.file(i['parquet']) for i in wide['parts']['AEC_FinResAnn'].values()])
            c.execute("""CREATE TEMP TABLE issues AS SELECT DISTINCT n.sid,n.report_period,n.part,m.pub,
              z.AnnouncementID notice_id,z.Title title,z.src_member,z.src_start FROM need n
              JOIN structured_dates d ON (d.symbol,d.period)=(left(n.sid,6),n.part) AND starts_with(d.member,'IPO|')
              JOIN editions o ON (o.sid,o.part,o.term,o.pub)=(n.sid,n.part,n.term,d.pub) AND o.clean AND o.adj=0 AND o.amt IS NOT NULL
              JOIN main_clocks m ON (m.symbol,m.period)=(d.symbol,n.report_period)
              JOIN an z ON z.Symbol=d.symbol AND z.DeclareDate::DATE=m.pub AND
                (list_contains(string_split(z.Accper,','),year(n.part)::VARCHAR) OR list_contains(string_split(z.Accper,','),year(n.report_period)::VARCHAR))
              WHERE n.role IN ('assets_py','equity_py') AND m.pub<n.hi AND n.template='general_only'""")
            records=[]
            for sid,main,part,day,id_,title,member,pos in c.sql('FROM issues ORDER BY ALL').fetchall():
                url=f'https://static.cninfo.com.cn/finalpage/{day}/{id_}.PDF'
                root=settings.raw/'official_filings'/'target_recovery_v1'/'endpoint_notices'
                rec=acquire(settings,reader,root,dict(symbol=sid,announced_on=str(day),url=url))
                sha=None;page=None;ok=False;status='missing_hashed_original'
                if rec.get('document'):
                    sha=rec['document']['sha256']
                    with fitz.open(reader.file(rec['document'])) as doc:
                        bodies=[compact(p.get_text(sort=True)) for p in doc]
                        ok,status,page=_notice_scope(bodies,sid)
                records.append((sid,main,part,day,id_,title,sha,rec.get('received'),url,member,pos,page,ok,status))
            public_rows(c,records,'original_scope',dict(sid='VARCHAR',report_period='DATE',part='DATE',pub='DATE',
                notice_id='VARCHAR',title='VARCHAR',sha='VARCHAR',received='VARCHAR',url='VARCHAR',member='VARCHAR',
                pos='BIGINT',page='INT',scope_only='BOOLEAN',document_reason='VARCHAR'))
            c.execute("""CREATE TEMP TABLE sums AS SELECT a.sid,a.pub,a.notice_id,e.ReportObject,e.stated_period,e.state_role,e.column_role,
                count(*) n,count(DISTINCT e.AccountingSubjectCode) nn,sum(e.adjustment_yuan) delta,
                bool_and(e.amount_status='exact' AND e.link_status='matched_id' AND
                         e.before_yuan+e.adjustment_yuan=e.after_yuan AND e.adjustment_yuan<>0 AND
                         (e.ReportObject='2' AND e.AccountingSubjectCode IN ('B001209000','B001201000') OR
                          e.ReportObject='3' AND e.AccountingSubjectCode IN ('C001014000','C001022000'))) IS TRUE reconciled,
                string_agg(e.src_member||'@'||e.src_start::VARCHAR,',' ORDER BY e.src_member,e.src_start) detail
                FROM original_scope a JOIN structured_events e ON (a.sid,a.pub,a.notice_id)=(e.security_id,e.event_day,e.AnnouncementID)
                GROUP BY 1,2,3,4,5,6,7;
                CREATE TEMP TABLE notice_review AS SELECT a.*,CASE
                WHEN NOT a.scope_only THEN a.document_reason
                WHEN EXISTS(SELECT 1 FROM structured_events e WHERE (e.security_id,e.event_day)=(a.sid,a.pub) AND
                    (e.AnnouncementID IS DISTINCT FROM a.notice_id OR e.ReportObject NOT IN ('2','3')
                    OR e.ReportObject IS NULL OR e.stated_period IS NULL)) THEN 'other_same_day_statement_or_unknown_scope'
                WHEN NOT EXISTS(SELECT 1 FROM sums s WHERE (s.sid,s.pub,s.notice_id)=(a.sid,a.pub,a.notice_id) AND s.ReportObject='2')
                  OR EXISTS(SELECT 1 FROM sums s WHERE (s.sid,s.pub,s.notice_id)=(a.sid,a.pub,a.notice_id) AND
                    (s.n<>2 OR s.nn<>2 OR s.delta IS DISTINCT FROM 0 OR NOT s.reconciled))
                  THEN 'line_item_reclassification_does_not_close'
                WHEN (SELECT count(*) FROM original_scope aa WHERE (aa.sid,aa.report_period,aa.part,aa.pub)=
                    (a.sid,a.report_period,a.part,a.pub))<>1 THEN 'multiple_same_day_notices'
                ELSE 'verified_flow_only_no_endpoint_change' END outcome,
                (SELECT string_agg(s.detail,'|' ORDER BY s.ReportObject,s.stated_period,s.state_role,s.column_role) FROM sums s
                   WHERE (s.sid,s.pub,s.notice_id)=(a.sid,a.pub,a.notice_id)) event_witness FROM original_scope a""")
            path=out/'notice_review.parquet';save(c,'FROM notice_review ORDER BY ALL',path)
            return {'notice_review':path},{'reviewed':len(records),'accepted':c.sql("SELECT count(*) FROM notice_review WHERE outcome='verified_flow_only_no_endpoint_change'").fetchone()[0]}
    with exclusive_file_lock(settings.state/'target_recovery_endpoint_notices.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def publish_revenue(settings,queue_ref,*,originals_ref=None,pairs_ref=None,supplement_ref=None,offering_ref=None):
    """Publish the six scoped amount fields. The profit branch supplies the shared physical read."""
    from .target_recovery_profit import publish_profit
    from .target_recovery_acquisition import INPUTS
    from .ml_disclosure_queue import V6
    queue=PublicationReader(settings).json(queue_ref);reader=PublicationReader(settings);pins=read(V9)
    if queue['dependencies']['parent']!=read(ANNUAL)['panel']:
        raise ValueError('Target queue differs from registered annual release')
    inputs=read(INPUTS)
    supplement_ref=supplement_ref or inputs['periodic_reports']
    offering_ref=offering_ref or inputs.get('offering_reports')
    notices_ref=publish_endpoint_notices(settings,queue_ref)
    originals_ref=originals_ref or inputs.get('offering_local_review') or publish_originals(settings,queue_ref)
    pairs_ref=pairs_ref or publish_profit(settings,queue_ref)
    originals=reader.json(originals_ref);shared=reader.json(pairs_ref)
    if originals['dependencies']['queue']!=queue_ref or shared['dependencies']['queue']!=queue_ref:
        raise ValueError('Target revenue inputs belong to another queue')
    # Both the shared source checkpoint and its enclosing profit publication pin the same paired pages.
    pairs_ref=shared['dependencies'].get('originals',pairs_ref)
    pair_ref=reader.json(pairs_ref)['outputs']['original_pairs']
    deps=dict(queue=queue_ref,baseline=read(ANNUAL)['panel'],originals=originals_ref,income_pages=pairs_ref,
              submitted_pages=pair_ref,supplement=supplement_ref,offering_reports=offering_ref,endpoint_notices=notices_ref,
              filings=pins['filings'],directory=pins['directory'],evidence=pins['evidence'],
              history=read(V4)['history'],periods=read(V4)['periods'],blockers=read(V6)['versions'],
              implementation={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('target_recovery_revenue',
              'ml_complete_evidence','annual_recovery_companions','ml_complete_print','profit_pilot_structured')})
    folder=settings.reports/'target_recovery_v1'/'revenue'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':1,'memory_limit':'1250MB','temp_directory':str(out/'scratch'),
                                    'preserve_insertion_order':'false'}) as c:
            c.execute('SET enable_progress_bar=false')
            bind_ref(c,reader,'days',queue['outputs']['days']);target_fields(c);_sources(c,reader,pins)
            raw_editions(c);_load_growth(c,reader)
            bind_ref(c,reader,'receipt_rows',originals['outputs']['printed'])
            bind_ref(c,reader,'phys',pair_ref)
            c.execute("""CREATE TEMP TABLE printed AS SELECT * FROM receipt_rows UNION ALL
                SELECT sid,part,term,pub,amount,carrier,doc_id,sha,url,concat_ws('|',sha||'@'||pdf_page::VARCHAR,unit,
                'consolidated',side,part::VARCHAR,'header='||header_page::VARCHAR,'issuer='||identity_page::VARCHAR,url),
                received,'periodic' FROM phys WHERE term='revenue' AND amount IS NOT NULL AND pdf_page>0 AND header_page>0
                AND identity_page>0 AND status IN ('printed_exact_version','printed_without_matching_version')
                AND (side='current' AND part=carrier OR side='comparative' AND part=last_day(carrier-INTERVAL '1 year'))""")
            for extra in (supplement_ref,offering_ref):
                if not extra:continue
                sup=reader.json(extra)
                if sup['dependencies']['queue']!=queue_ref:raise ValueError('Supplement target mismatch')
                bind_ref(c,reader,'extra_printed',sup['outputs']['printed'])
                c.execute('INSERT INTO printed BY NAME FROM extra_printed')
            nominate(c)
            bind_ref(c,reader,'notice_review',reader.json(notices_ref)['outputs']['notice_review'])
            c.execute("""CREATE TEMP TABLE reconciled AS SELECT n.* REPLACE(
                'printed_target_reviewed_endpoint_notice' AS route,
                concat_ws('|',n.witness,'notice='||a.notice_id,a.sha||'@'||a.page::VARCHAR,a.url,
                'AEC='||a.member||'@'||a.pos::VARCHAR,a.event_witness) AS witness,
                greatest(n.received,a.received) AS received)
                FROM proposals n JOIN notice_review a USING(sid,report_period,part,pub)
                WHERE n.route='target_reconfirmed_ipo_pair' AND a.outcome='verified_flow_only_no_endpoint_change';
                INSERT INTO proposals BY NAME FROM reconciled;
                INSERT INTO structured_candidates BY NAME SELECT sid,part,term,pub,amt,carrier,template,entity,route,witness,
                received,max(cutoff) cutoff FROM reconciled GROUP BY ALL""")
            print('Target field nominations',c.execute('SELECT count(*) FROM structured_candidates').fetchone()[0],flush=True)
            review_intervals(c,reader,pins)
            c.execute("""CREATE TEMP TABLE field_review AS WITH counts AS (
                SELECT n.*,(SELECT count(*) FROM printed a WHERE (a.sid,a.part,a.term)=(n.sid,n.part,n.term)
                    AND a.pub<n.hi AND (a.origin='offering' OR a.carrier IN(n.report_period,n.part))) printed_cells,
                (SELECT count(*) FROM version_rows e WHERE e.sid=n.sid AND e.part=n.part AND e.pub<n.hi AND
                    CASE n.term WHEN 'revenue' THEN e.revenue WHEN 'assets' THEN e.assets ELSE e.equity END IS NOT NULL) dated_editions,
                (SELECT count(*) FROM native x WHERE (x.sid,x.part,x.term)=(left(n.sid,6),n.part,n.term) AND x.amt IS NOT NULL) native_amounts,
                (SELECT string_agg(DISTINCT d.decision,'|' ORDER BY d.decision) FROM proposals a JOIN decisions d USING(sid,part,term,pub,amt,carrier,template,route,witness)
                    WHERE (a.sid,a.report_period,a.role)=(n.sid,n.report_period,n.role)) v9_decisions,
                (SELECT count(*) FROM approved a WHERE (a.security_id,a.report_period,a.role)=(n.sid,n.report_period,n.role)) accepted_days,
                (SELECT count_if(price_volume_valid) FROM approved a WHERE (a.security_id,a.report_period,a.role)=(n.sid,n.report_period,n.role)) accepted_eligible
                FROM need n) SELECT *,CASE WHEN accepted_days=days THEN 'verified_all_target_days'
                WHEN accepted_days>0 THEN 'verified_partial_interval' WHEN v9_decisions LIKE '%accepted%' THEN 'expires_or_scope_blocks_before_signal'
                WHEN v9_decisions IS NOT NULL THEN v9_decisions WHEN printed_cells>0 THEN 'printed_amount_without_required_independent_version'
                WHEN dated_editions=0 THEN 'no_dated_amount_or_target_original' WHEN native_amounts=0 THEN 'missing_native_amount_and_named_target_original'
                ELSE 'field_period_version_or_independent_carrier_unverified' END outcome FROM counts""")
            checks=c.execute("""SELECT count(*)-count(DISTINCT(month_key,ord,field)),count_if(pub>=trade_date::DATE
                OR last_day<trade_date::DATE OR new_value IS NULL OR witness IS NULL) FROM approved""").fetchone()
            if any(checks):raise ValueError('Overlapping, expired or untraceable target field')
            paths={n:out/(n+'.parquet') for n in ('approved','field_review','nominations','accepted_intervals')}
            for n,t in [('approved','approved'),('field_review','field_review'),('nominations','proposals'),('accepted_intervals','approved_intervals')]:
                save(c,'FROM '+t+' ORDER BY ALL',paths[n])
            stats=dict(patches=c.execute('SELECT count(*) FROM approved').fetchone()[0],
                report_fields=c.execute('SELECT count(*) FROM need').fetchone()[0],
                eligible_patches=c.execute('SELECT count_if(price_volume_valid) FROM approved').fetchone()[0])
            return paths,stats
    with exclusive_file_lock(settings.state/'target_recovery_revenue.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
