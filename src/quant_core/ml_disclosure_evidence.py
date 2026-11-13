"""Four monetary fields from versioned statements, matched disclosures, and field-level evidence."""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_queue import V5
from .ml_disclosure_queue import CONNECT, NAME, PROJECT_ROOT, TERMS, V4, V6, V7, bind_ref
from .published_experiments import PublicationReader
from .style_coverage_sources import TERMS as FIELD_MAP, bind
from .style_panel import save

FINANCIAL_CORE = PROJECT_ROOT/'config/financial_release_v2.json'
REPAIR = PROJECT_ROOT/'config/financial_repair_release_v2.json'


def public_rows(c, rows, name, columns):
    frame=pd.DataFrame.from_records(rows,columns=list(columns))
    c.register(name+'_raw',frame)
    casts=','.join(f'"{col}"::{typ} AS "{col}"' for col,typ in columns.items())
    c.execute(f'CREATE TEMP TABLE {name} AS SELECT {casts} FROM {name}_raw')


def start(c,r,pins):
    q=r.json(pins['plan'])
    history=r.json(read(V4)['history'])
    catalog=r.json(history['dependencies']['catalog'])
    wide=r.json(catalog['dependencies']['wide'])
    core=r.json(r.json(read(V5)['evidence'])['dependencies']['financial'])
    bind_ref(c,r,'q',q['outputs']['queue'])
    c.execute("CREATE TEMP TABLE need AS SELECT security_id,part,min(lo) lo,max(hi) hi FROM q GROUP BY 1,2")
    bind_ref(c,r,'iar',history['outputs']['dates'])
    bind_ref(c,r,'facts',history['outputs']['facts'])
    bind_ref(c,r,'events',catalog['events'])
    bind_ref(c,r,'printed',core['independent_checks'])
    bind_ref(c,r,'journal',history['dependencies']['journal'])
    bind_ref(c,r,'guards',r.json(read(REPAIR)['core'])['outputs']['field_events'])
    bind_ref(c,r,'v7proof',r.json(read(V7)['evidence'])['outputs']['proofs'])
    bind_ref(c,r,'review',r.json(read(V6)['versions'])['outputs']['assessment'])
    bind_ref(c,r,'scope_events',r.json(read(V6)['versions'])['outputs']['comparison_guards'])
    bind(c,'raw_panda',[r.file(x['file']) for x in core['partitions']])
    required=['FS_Comins','FS_Combas','FI_T1','FI_T5','FI_T8','AEC_FinResAnn']
    for t in required:
        if any(v['rejected'] for v in wide['parts'][t].values()) or any(v['table']==t for v in wide['failed']):
            raise ValueError('Incomplete native table '+t)
        bind(c,t,[r.file(x['parquet']) for x in wide['parts'][t].values()])
    definitions={v['id']:v for v in r.json(catalog['outputs']['fields'])}
    for term in TERMS:
        _,tab,col=FIELD_MAP[term]
        field=definitions['csmar.'+tab+'.'+col]
        if len(field['source_definitions'])!=1 or field['unit']!='元':
            raise ValueError('Currency or unit not verified for '+term)
    ratio_defs={'FI_T1.F010601A':('营运资金','元'),'FI_T1.F010101A':('流动比率','ratio'),
        'FI_T1.F011201A':('资产负债率','ratio'),'FI_T5.F050201B':('总资产净利润率(ROA)A','ratio'),
        'FI_T5.F051501B':('营业净利率','ratio'),'FI_T5.F053001B':('归属于母公司净资产收益率(ROE)A','ratio'),
        'FI_T8.F081301B':('归属于母公司净利润增长率','ratio'),'FI_T8.F081002B':('净利润增长率B','ratio')}
    for k,(label,unit) in ratio_defs.items():
        field=definitions['csmar.'+k]
        directly_calibrated=k in ('FI_T5.F053001B','FI_T8.F081301B') and field['unit']=='unknown'
        if field['name']!=label or not (field['unit']==unit or directly_calibrated) or len(field['source_definitions'])!=1:
            raise ValueError('CSMAR validation definition mismatch '+k)
    mapped=','.join(f"('{k}','{FIELD_MAP[k][0]}','{FIELD_MAP[k][2]}')" for k in TERMS)
    c.execute('CREATE TEMP TABLE mapping AS SELECT * FROM (VALUES '+mapped+') z(term,field,code)')
    # Include carrier reports for cross-checking the comparative columns printed at their date.
    c.execute("""CREATE TEMP TABLE ps AS SELECT p.*,report_end::DATE AS part,announced_on::DATE AS pub,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM raw_panda p
        WHERE EXISTS (SELECT 1 FROM need n WHERE n.security_id=p.security_id)""")
    c.execute("""CREATE TEMP VIEW clean AS SELECT * FROM ps WHERE security_id=stock_code AND copies=1
        AND balance_check='pass' AND current_assets IS NOT NULL AND current_liabilities IS NOT NULL
        AND reported_currency IN ('CNY','unspecified_by_supplier') AND reported_unit IN ('元','unspecified_by_supplier')
        AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND pub>=part""")
    for t,alias in [('FS_Comins','ins'),('FS_Combas','bal')]:
        c.execute(f"""CREATE TEMP VIEW {alias} AS SELECT * FROM {t} WHERE Typrep='A'
             QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    for t,alias in [('FI_T1','liquid'),('FI_T5','return_ratios'),('FI_T8','growth')]:
        c.execute(f"""CREATE TEMP VIEW {alias} AS SELECT * FROM {t} WHERE Typrep='A' AND Source IN ('0','1')
            QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper,Source)=1""")
    refs=r.json(read(FINANCIAL_CORE)['core'])['dependencies']['evidence']['documents']
    documents=r.json(refs)['files']
    regular=[(x['symbol'],x['quarter'],x['announced_on'],x['url']) for x in documents
             if x.get('quarter') and x.get('kind')=='report' and date_evidence(x)
             and not any(v in x['title'] for v in ('英文','摘要','正文'))]
    if pins.get('filings'):
        for x in r.json(r.json(pins['filings'])['outputs']['filings'])['documents']:
            if x.get('document') and x['kind']=='report' and date_evidence(x):
                regular.append((x['symbol'],x['quarter'],x['announced_on'],x['url']))
    public_rows(c,regular,'directory_reports',dict(sid='VARCHAR',quarter='VARCHAR',pub='DATE',url='VARCHAR'))
    c.execute("""CREATE TEMP TABLE official_periods AS SELECT sid,make_date(left(quarter,4)::int,right(quarter,1)::int*3,1)
        + INTERVAL '1 month'-INTERVAL '1 day' AS part,min(pub) pub,min(url) url FROM directory_reports
        GROUP BY 1,2 HAVING count(DISTINCT pub)=1""")
    c.execute("""CREATE TEMP TABLE dates AS
        SELECT symbol,period,pub,member FROM iar
        UNION ALL SELECT left(o.sid,6),o.part::DATE,o.pub,o.url FROM official_periods o
        ANTI JOIN iar d ON d.symbol=left(o.sid,6) AND d.period=o.part""")
    if pins.get('directory'):
        directory=r.json(r.json(pins['directory'])['outputs']['directory'])
        offers=[(x['symbol'],x['pub'],x['url'],x['receipt']['sha256']) for x in directory['rows']]
    else:
        offers=[]
    public_rows(c,offers,'offers',dict(sid='VARCHAR',pub='DATE',url='VARCHAR',receipt='VARCHAR'))
    c.execute("""CREATE TEMP TABLE anchors AS
        SELECT n.security_id,n.part,d.pub,'regular' kind,d.member AS witness,'0' AS fi_source
        FROM need n JOIN dates d ON d.symbol=left(n.security_id,6) AND d.period=n.part
        UNION ALL SELECT n.security_id,n.part,o.pub,'offering',min(o.url)||'|'||min(o.receipt),'1' FROM need n
        JOIN offers o ON o.sid=n.security_id AND o.pub BETWEEN n.part AND n.hi-1
        ANTI JOIN dates d ON d.symbol=left(n.security_id,6) AND d.period=n.part AND d.pub<=o.pub
        GROUP BY n.security_id,n.part,o.pub""")
    c.execute("""CREATE TEMP TABLE notices AS SELECT DISTINCT Symbol,try_cast(trim(y) AS INT) yr,
        try_cast(DeclareDate AS DATE) pub FROM AEC_FinResAnn,unnest(string_split(Accper,',')) a(y)""")
    c.execute("""CREATE TEMP TABLE proposed(security_id VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(30,2),
        route VARCHAR,witness VARCHAR,version_id VARCHAR,received VARCHAR)""")
    c.execute("""CREATE MACRO rounded_match(x,y) AS (isfinite(x) AND isfinite(y) AND abs(x-y)<=0.00000051)""")
    # These two FI fields do not have a catalog unit tag. Verify the actual decimal scale against
    # native uncorrected CNY statements before using either as a cross-check.
    controls = [
        """SELECT i.B002000101::DOUBLE/b.A003100000::DOUBLE AS calculated,f.F053001B::DOUBLE AS reported
           FROM return_ratios f JOIN ins i USING(Stkcd,Accper,Typrep) JOIN bal b USING(Stkcd,Accper,Typrep)
           WHERE f.Source='0' AND i.IfCorrect='0' AND b.IfCorrect='0' AND b.A003100000::DOUBLE>0""",
        """SELECT (i.B002000101::DOUBLE-j.B002000101::DOUBLE)/j.B002000101::DOUBLE AS calculated,
           f.F081301B::DOUBLE AS reported FROM growth f JOIN ins i USING(Stkcd,Accper,Typrep)
           JOIN ins j ON i.Stkcd=j.Stkcd AND j.Accper::DATE=last_day(i.Accper::DATE-INTERVAL '1 year')
           WHERE f.Source='0' AND i.IfCorrect='0' AND j.IfCorrect='0' AND j.B002000101::DOUBLE>0"""]
    for query in controls:
        n,passed=c.execute('SELECT count(*),count_if(rounded_match(calculated,reported)) FROM ('+query+
                           ') WHERE reported<>0 AND calculated IS NOT NULL').fetchone()
        if n<100 or passed!=n:
            raise ValueError('Unverified compiled FI unit or formula')


def supplier_evidence(c):
    # Same disclosure package: a yuan-denominated working-capital identity fixes scale.
    # Ratios are used solely to check supplied CNY amounts; never invert a rounded ratio.
    c.execute("""CREATE TEMP TABLE packages AS SELECT a.*,p.version_id,p.retrieved_at,p.parent_profit,p.net_profit,
        p.parent_equity,p.total_assets,p.if_adjusted,
        i.B002000101::DECIMAL(30,2) cs_parent,i.B002000000::DECIMAL(30,2) cs_net,
        b.A003100000::DECIMAL(30,2) cs_equity,b.A001000000::DECIMAL(30,2) cs_assets,
        i.src_member||'@'||i.src_start::VARCHAR ins_pos,b.src_member||'@'||b.src_start::VARCHAR bal_pos,
        l.src_member||'@'||l.src_start::VARCHAR||'|'||f.src_member||'@'||f.src_start::VARCHAR fi_pos,
        abs(p.current_assets-p.current_liabilities-l.F010601A::DOUBLE)<0.011
          AND abs(l.F010601A::DOUBLE)>1 AND rounded_match(p.current_assets/nullif(p.current_liabilities,0),l.F010101A::DOUBLE)
          AND rounded_match(p.total_liabilities/nullif(p.total_assets,0),l.F011201A::DOUBLE)
          AND p.total_assets>0 AND abs(p.total_assets-p.total_liabilities-p.total_equity)<=0.02 AS currency_scope,
        p.parent_equity>0 AND abs(p.parent_profit)>0 AND rounded_match(p.parent_profit/p.parent_equity,f.F053001B::DOUBLE)
          AS parent_ratio,
        p.net_profit<>0 AND p.revenue>0 AND rounded_match(p.net_profit/p.revenue,f.F051501B::DOUBLE)
          AND rounded_match(p.net_profit/nullif(p.total_assets,0),f.F050201B::DOUBLE) AS net_ratio,
        p.total_liabilities=b.A002000000::DECIMAL(30,2) AND p.total_equity=b.A003000000::DECIMAL(30,2)
          AND p.total_assets=b.A001000000::DECIMAL(30,2) AND p.parent_equity=b.A003100000::DECIMAL(30,2) bs_match,
        p.revenue=i.B001101000::DECIMAL(30,2) AND p.pretax_profit=i.B001000000::DECIMAL(30,2) inc_match
        FROM anchors a JOIN clean p ON p.security_id=a.security_id AND p.part=a.part AND p.pub=a.pub AND p.if_adjusted=0
        LEFT JOIN ins i ON i.Stkcd=left(a.security_id,6) AND i.Accper::DATE=a.part
        LEFT JOIN bal b ON b.Stkcd=left(a.security_id,6) AND b.Accper::DATE=a.part
        LEFT JOIN liquid l ON l.Stkcd=left(a.security_id,6) AND l.Accper::DATE=a.part AND l.Source=a.fi_source
        LEFT JOIN return_ratios f ON f.Stkcd=l.Stkcd AND f.Accper=l.Accper AND f.Source=l.Source""")
    c.execute("""INSERT INTO proposed SELECT security_id,part,t.term,pub,t.amt,
        CASE WHEN kind='offering' THEN 'ipo_dated_package' ELSE 'regular_dated_native' END,
        concat_ws('|',witness,ins_pos,bal_pos,fi_pos),version_id,retrieved_at FROM packages
        CROSS JOIN LATERAL (VALUES
        ('parent_profit',parent_profit,cs_parent=parent_profit AND inc_match),
        ('profit',net_profit,cs_net=net_profit AND inc_match),
        ('assets',total_assets,bs_match),('parent_equity',parent_equity,bs_match)) t(term,amt,native_match)
        WHERE (kind='regular' AND native_match OR kind='offering' AND currency_scope AND parent_ratio AND net_ratio
          AND (cs_parent IS NULL OR cs_parent=parent_profit) AND (cs_net IS NULL OR cs_net=net_profit)
          AND (cs_assets IS NULL OR cs_assets=total_assets) AND (cs_equity IS NULL OR cs_equity=parent_equity))
        AND t.amt IS NOT NULL""")
    # A fresh regular report carries last year's YTD profit. Verify both printed period roles,
    # the carrier's current numbers, pre-existing same-period version and native YoY definition.
    c.execute("""INSERT INTO proposed WITH pairs AS (
        SELECT q.security_id,q.part,d.pub,d.member,g.src_member||'@'||g.src_start::VARCHAR growth_pos,
        i.src_member||'@'||i.src_start::VARCHAR carrier_pos,p.version_id,p.retrieved_at,cur.version_id cur_version,
        p.net_profit,p.parent_profit,cur.net_profit now_net,cur.parent_profit now_parent,
        g.F081002B::DOUBLE net_growth,g.F081301B::DOUBLE parent_growth,
        prev.B002000000::DECIMAL(30,2) cs_net,prev.B002000101::DECIMAL(30,2) cs_parent
        FROM need q JOIN dates d ON d.symbol=left(q.security_id,6)
          AND d.period=last_day(q.part+INTERVAL '1 year') AND d.pub<q.hi
        JOIN clean p ON p.security_id=q.security_id AND p.part=q.part AND p.pub=d.pub AND p.if_adjusted=1
        JOIN clean cur ON cur.security_id=q.security_id AND cur.pub=d.pub AND cur.part=d.period AND cur.if_adjusted=0
        JOIN ins i ON i.Stkcd=d.symbol AND i.Accper::DATE=d.period
          AND i.B002000101::DECIMAL(30,2)=cur.parent_profit AND i.B002000000::DECIMAL(30,2)=cur.net_profit
          AND i.B001101000::DECIMAL(30,2)=cur.revenue
        JOIN growth g ON g.Stkcd=d.symbol AND g.Accper::DATE=d.period AND g.Source='0'
        LEFT JOIN ins prev ON prev.Stkcd=d.symbol AND prev.Accper::DATE=q.part)
        SELECT security_id,part,x.term,pub,x.amt,'carrier_comparative_profit',
        concat_ws('|',member,growth_pos,carrier_pos,cur_version),version_id,retrieved_at FROM pairs
        CROSS JOIN LATERAL (VALUES ('parent_profit',parent_profit,now_parent,parent_growth,cs_parent),
           ('profit',net_profit,now_net,net_growth,cs_net)) x(term,amt,cur,growth,native)
        WHERE x.amt>0 AND (x.native IS NULL OR x.native=x.amt)
        AND rounded_match((x.cur-x.amt)/x.amt,x.growth)""")


def filing_evidence(c,r,pins):
    # The independent archive binds the printed column, accounting basis, unit and issuer.
    c.execute("""INSERT INTO proposed SELECT n.security_id,n.part,m.term,z.disclosure_date::DATE,
        z.amount_cny::DECIMAL(30,2),'archived_original_'||z."column",
        z.document_sha256||'@'||z.pdf_page::VARCHAR,coalesce(z.version_id,'printed'),z.pdf_received_at::VARCHAR
        FROM printed z JOIN mapping m USING(field) JOIN need n ON n.security_id=z.stock_code
        AND z.report_period=year(n.part)::VARCHAR||'q'||quarter(n.part)::VARCHAR
        WHERE z.reason IN ('matched','official_filing_without_supplier_row')
        AND z.issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name')
        AND z.scope='consolidated' AND z.currency='CNY' AND z.accounting_standard='PRC_CAS'
        AND z.document_kind IN ('report','corrected_report') AND NOT coalesce(z.independent_conflict,false)
        AND nullif(z.evidence_issue,'') IS NULL AND z.pdf_page>0 AND length(z.document_sha256)=64
        AND z.disclosure_date::DATE<n.hi AND ((m.term IN ('profit','parent_profit') AND z.period_basis='ytd')
        OR (m.term IN ('assets','parent_equity') AND z.period_basis='instant' AND z."column"='current'))""")
    if pins.get('cells'):
        rows=r.json(r.json(pins['cells'])['outputs']['cells'])['rows']
    else:
        rows=[]
    public_rows(c,rows,'target_cells',dict(symbol='VARCHAR',part='DATE',term='VARCHAR',pub='DATE',
        amt='DECIMAL(30,2)',route='VARCHAR',witness='VARCHAR',received='VARCHAR'))
    c.execute("""INSERT INTO proposed SELECT n.security_id,n.part,t.term,t.pub,t.amt,t.route,t.witness,
        'printed',t.received FROM need n JOIN target_cells t ON n.security_id=t.symbol AND n.part=t.part
        AND t.pub>=n.part AND t.pub<n.hi""")


def intervals(c):
    # Every distinct source version can end the preceding interval, including ambiguous ones.
    c.execute("""CREATE TEMP TABLE observations AS SELECT p.security_id,p.part,p.pub,t.term,t.amt::DECIMAL(30,2) amt,
        p.copies,p.version_id,p.balance_check,p.if_adjusted FROM ps p JOIN need n USING(security_id,part)
        CROSS JOIN LATERAL (VALUES ('profit',p.net_profit),('parent_profit',p.parent_profit),
          ('parent_equity',p.parent_equity),('assets',p.total_assets)) t(term,amt)""")
    c.execute("""CREATE TEMP TABLE native_events AS SELECT DISTINCT n.security_id,n.part,m.term,
        try_cast(trim(d) AS DATE) pub FROM need n JOIN mapping m ON true JOIN
        (SELECT Stkcd,Accper,DeclareDate,'profit' family FROM ins UNION ALL
         SELECT Stkcd,Accper,DeclareDate,'balance' FROM bal) f ON f.Stkcd=left(n.security_id,6) AND f.Accper::DATE=n.part
        AND (f.family='profit')=(m.term IN ('profit','parent_profit')), unnest(string_split(f.DeclareDate,',')) x(d)
        WHERE nullif(trim(d),'') IS NOT NULL""")
    c.execute("""CREATE TEMP TABLE blockers AS
        SELECT security_id,part,term,pub FROM native_events
        UNION SELECT n.security_id,n.part,m.term,a.pub FROM need n JOIN notices a ON a.Symbol=left(n.security_id,6)
          AND a.yr=year(n.part) CROSS JOIN mapping m
        UNION SELECT n.security_id,n.part,m.term,e.event_day::DATE FROM need n JOIN events e ON e.security_id=n.security_id
          AND (e.stated_period=n.part OR (e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(n.part)))
          JOIN mapping m ON m.code=e.AccountingSubjectCode OR e.AccountingSubjectCode IS NULL
        UNION SELECT n.security_id,n.part,m.term,g.day::DATE FROM need n JOIN guards g ON g.security_id=n.security_id
          AND g.report_period=year(n.part)::VARCHAR||'q'||quarter(n.part)::VARCHAR JOIN mapping m USING(field)
          WHERE nullif(g.field_guard,'') IS NOT NULL
        UNION SELECT n.security_id,n.part,m.term,j.disclosure_date::DATE FROM need n JOIN journal j ON j.security_id=n.security_id
          AND j.report_period=year(n.part)::VARCHAR||'q'||quarter(n.part)::VARCHAR JOIN mapping m USING(field)
        UNION SELECT security_id,part,term,starts-1 FROM facts JOIN need USING(security_id,part)
        UNION SELECT security_id,part,term,pub FROM v7proof JOIN need USING(security_id,part)
        UNION SELECT security_id,part,term,last_signal_day FROM v7proof JOIN need USING(security_id,part)
          WHERE last_signal_day IS NOT NULL""")
    c.execute("""CREATE TEMP TABLE candidates AS SELECT p.*,m.field,p.route LIKE '%original_%' is_original,
        count(DISTINCT p.amt) OVER(PARTITION BY p.security_id,p.part,p.term,p.pub) choices
        FROM proposed p JOIN mapping m USING(term) WHERE p.amt IS NOT NULL AND p.pub>=p.part""")
    c.execute("""CREATE TEMP TABLE decisions AS SELECT p.*,CASE
        WHEN choices<>1 THEN 'candidate_amount_conflict'
        WHEN EXISTS (SELECT 1 FROM observations o WHERE (o.security_id,o.part,o.term)=(p.security_id,p.part,p.term)
          AND (o.pub IS NULL OR o.pub=p.pub AND (o.copies<>1 OR o.amt IS NOT NULL AND (o.amt<>p.amt OR o.balance_check<>'pass'))))
          THEN 'competing_supplier_version'
        WHEN EXISTS (SELECT 1 FROM blockers b WHERE (b.security_id,b.part,b.term)=(p.security_id,p.part,p.term) AND b.pub IS NULL)
          THEN 'undated_revision'
        WHEN EXISTS (SELECT 1 FROM notices a WHERE a.Symbol=left(p.security_id,6) AND a.pub=p.pub AND
           (a.yr=year(p.part) OR p.route LIKE '%comparative%' AND a.yr=year(p.part)+1))
          THEN 'revision_on_disclosure_day'
        WHEN EXISTS (SELECT 1 FROM events e WHERE e.security_id=p.security_id AND e.event_day=p.pub AND
          (e.stated_period=p.part OR e.stated_period IS NULL OR p.route LIKE '%comparative%' AND
           e.stated_period=last_day(p.part+INTERVAL '1 year'))) THEN 'revision_on_disclosure_day'
        WHEN EXISTS (SELECT 1 FROM guards g WHERE g.security_id=p.security_id AND g.field=p.field AND
          g.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND g.day::DATE=p.pub AND
          nullif(g.field_guard,'') IS NOT NULL AND NOT (p.is_original AND g.field_guard='comparative_close_basis_unresolved'))
          THEN 'known_field_guard'
        WHEN EXISTS (SELECT 1 FROM journal j WHERE j.security_id=p.security_id AND j.field=p.field AND
          j.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND j.disclosure_date::DATE=p.pub AND
          (j.status<>'valid' OR j.value::DECIMAL(30,2) IS DISTINCT FROM p.amt)) THEN 'existing_field_conflict'
        WHEN EXISTS (SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term)=(p.security_id,p.part,p.term)
             AND f.starts=p.pub+1 AND (f.route='same_day_amount_conflict' OR f.amount<>p.amt)) THEN 'existing_version_conflict'
        WHEN EXISTS (SELECT 1 FROM v7proof v WHERE (v.security_id,v.part,v.term)=(p.security_id,p.part,p.term)
             AND v.pub<=p.pub AND (v.last_signal_day IS NULL OR v.last_signal_day>p.pub) AND v.amt<>p.amt)
             THEN 'v7_amount_conflict'
        WHEN p.term='parent_profit' AND EXISTS(SELECT 1 FROM review v WHERE (v.security_id,v.part)=(p.security_id,p.part))
             THEN 'prior_subject_review'
        ELSE 'admitted' END AS decision FROM candidates p""")
    c.execute("""CREATE TEMP TABLE proofs8 AS WITH dated AS (
        SELECT p.*,least(
            (SELECT min(b.pub) FROM blockers b WHERE (b.security_id,b.part,b.term)=(p.security_id,p.part,p.term) AND b.pub>p.pub),
            (SELECT min(o.pub) FROM observations o WHERE (o.security_id,o.part,o.term)=(p.security_id,p.part,p.term)
             AND o.pub>p.pub AND (o.copies<>1 OR o.amt IS DISTINCT FROM p.amt OR o.balance_check<>'pass')),
            (SELECT min(d.pub) FROM decisions d WHERE (d.security_id,d.part,d.term)=(p.security_id,p.part,p.term) AND d.pub>p.pub),
            (SELECT min(a.pub) FROM notices a WHERE p.route LIKE '%comparative%' AND a.Symbol=left(p.security_id,6)
              AND a.yr=year(p.part)+1 AND a.pub>p.pub)) AS last_signal_day
        FROM decisions p WHERE decision='admitted')
        SELECT security_id,part,term,pub,last_signal_day,amt,route,witness,version_id,received FROM dated
        QUALIFY row_number() OVER(PARTITION BY security_id,part,term,pub ORDER BY is_original DESC,route,witness,version_id)=1""")


def evidence(settings,pins):
    r=PublicationReader(settings)
    deps={k:pins[k] for k in ('plan','directory','filings','cells') if k in pins}
    deps.update(v7=read(V7)['evidence'],v4=read(V4)['history'],v6=read(V6)['versions'],
                financial=r.json(read(V5)['evidence'])['dependencies']['financial'],repair=read(REPAIR)['core'],
                docs=read(FINANCIAL_CORE)['core'],engine=sha256(Path(__file__)))
    folder=settings.reports/NAME/'evidence'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            start(c,r,pins)
            supplier_evidence(c)
            filing_evidence(c,r,pins)
            intervals(c)
            paths={k:out/(k+'.parquet') for k in ('proofs','audit','anchors','field_status')}
            save(c,'SELECT * FROM proofs8 ORDER BY security_id,part,term,pub',paths['proofs'])
            save(c,'SELECT * FROM decisions ORDER BY security_id,part,term,pub,route',paths['audit'])
            save(c,'FROM anchors ORDER BY security_id,part,pub',paths['anchors'])
            save(c,"""SELECT n.security_id,n.part,m.term,n.lo,n.hi,
                (SELECT count(*) FROM observations o WHERE (o.security_id,o.part,o.term)=(n.security_id,n.part,m.term)
                 AND o.amt IS NOT NULL AND o.pub<n.hi) panda_observations,
                (SELECT min(a.pub) FROM anchors a WHERE (a.security_id,a.part)=(n.security_id,n.part) AND a.pub<n.hi) first_anchor,
                (SELECT count(*) FROM decisions d WHERE (d.security_id,d.part,d.term)=(n.security_id,n.part,m.term) AND d.pub<n.hi) candidates,
                (SELECT count(*) FROM proofs8 p WHERE (p.security_id,p.part,p.term)=(n.security_id,n.part,m.term)
                 AND p.pub<n.hi AND (p.last_signal_day IS NULL OR p.last_signal_day>=n.lo)) intervals
                FROM need n CROSS JOIN mapping m ORDER BY 1,2,3""",paths['field_status'])
            stats={k:c.execute('SELECT count(*) FROM '+t).fetchone()[0] for k,t in
                   [('proofs','proofs8'),('candidate_fields','decisions'),('packages','packages'),('anchors','anchors')]}
            return paths,stats
    with exclusive_file_lock(settings.state/(NAME+'-evidence.lock')):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')

