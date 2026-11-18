"""Confirm a previously printed annual profit in a later dated supplier package."""
from pathlib import Path

import duckdb

from .ml_complete_queue import bind_ref, read
from .ml_finance_plan import PINS as V4
from .ml_finance_history import SECTORS
from .style_coverage_sources import bind


ROUTE = 'annual_profit_dated_package'


def structured_candidates(con, reader, pins, *, expanded=False):
    """Build structured_candidates in the V9 candidate schema from the pilot's actual missing fiscal-year roles.

    Invoke after build_queue. The later quarterly document dates the package. Its income statement
    does not itself print the previous full-year figure. The signed amount comes from the annual PDF.
    Persist the result only after the V9 rejection and interval rules have been applied.
    """
    evidence = reader.json(pins['evidence'])
    catalog = reader.json(reader.json(read(V4)['history'])['dependencies']['catalog'])
    wide = reader.json(catalog['dependencies']['wide'])
    fields = {v['id']:v for v in reader.json(catalog['outputs']['fields'])}
    for code,name in [('B002000000','净利润'),('B002000101','归属于母公司所有者的净利润')]:
        field = fields['csmar.FS_Comins.'+code]
        if field['name']!=name or field['unit']!='元' or not field['source_definitions']:
            raise ValueError('CSMAR profit field definition mismatch')
    for name,key in [('structured_proofs','proofs'),('structured_dates','main_dates'),('structured_decisions','decisions')]:
        bind_ref(con,reader,name,evidence['outputs'][key])
    bind_ref(con,reader,'structured_filings',reader.json(pins['filings'])['outputs']['traces'])
    bind_ref(con,reader,'structured_events',catalog['events'])
    core = reader.json(evidence['dependencies']['financial'])
    bind(con,'structured_versions_source',[reader.file(v['file']) for v in core['partitions']])
    bind(con,'structured_statements',[reader.file(v['parquet']) for v in wide['parts']['FS_Comins'].values()])
    if expanded:
        expanded_needs(con,reader,pins)
    else:
        con.execute("""CREATE OR REPLACE TEMP TABLE structured_needs AS SELECT security_id sid,part,report_period carrier,
            CASE role WHEN 'parent_fy' THEN 'parent_profit' ELSE 'profit' END term,max(trade_date::DATE) hi
            FROM pilot_field_diagnostics WHERE needed AND amount IS NULL AND baseline_pure_profit_day
              AND role IN ('parent_fy','net_fy') AND security_id=stock_code AND month(part)=12
            GROUP BY 1,2,3,4""").fetchall()
    # Use the classification of the fiscal year and the actual later carrier, including company-period changes.
    parts = []
    for prefix in SECTORS.values():
        for suffix in ('bas','ins','scfd','scfi'):
            tab = prefix+suffix
            bind(con,'structured_'+tab,[reader.file(v['parquet']) for v in wide['parts'][tab].values()])
            parts.append(f"SELECT Stkcd,EndDate::DATE period FROM structured_{tab} WHERE Typrep='A'")
    con.execute('CREATE OR REPLACE TEMP TABLE structured_sector_periods AS SELECT DISTINCT * FROM ('+
                ' UNION ALL '.join(parts)+')').fetchall()
    con.execute("""CREATE OR REPLACE TEMP TABLE structured_versions AS SELECT p.security_id sid,
        p.report_end::DATE part,p.announced_on::DATE pub,p.if_adjusted adj,p.version_id,p.retrieved_at::VARCHAR received,
        p.parent_profit::DECIMAL(32,2) parent,p.net_profit::DECIMAL(32,2) net,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
        (p.security_id=p.stock_code AND p.balance_check='pass' AND p.same_day_contents=1 AND
         p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier') AND
         p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
         p.statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE clean
        FROM structured_versions_source p WHERE EXISTS(SELECT 1 FROM structured_needs k WHERE k.sid=p.security_id)""").fetchall()
    con.execute("""CREATE OR REPLACE TEMP TABLE structured_native AS SELECT Stkcd symbol,Accper::DATE part,
        B002000101::DECIMAL(32,2) parent,B002000000::DECIMAL(32,2) net,src_member,src_start
        FROM structured_statements n WHERE Typrep='A' AND EXISTS(
            SELECT 1 FROM structured_needs k WHERE left(k.sid,6)=n.Stkcd)
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""").fetchall()
    reconfirm(con)


def expanded_needs(con, reader, pins):
    """Read every eligible V9 security-day with an actual missing fiscal-year component, even if other factors lack inputs."""
    from .profit_pilot_queue import historical_components,select_baseline
    panel = reader.json(pins['panel'])
    if pins.get('published') is not True or panel['dependencies']['stage']!='complete':
        raise ValueError('Structured expansion requires a published V9 panel')
    months = [reader.json(ref) for ref in panel['months'].values()]
    bind(con,'gaps',[reader.file(m['outputs']['gap_decisions']) for m in months])
    select_baseline(con,50)
    con.execute('CREATE TEMP TABLE frozen_pilot_keys AS FROM pilot_selection').fetchall()
    con.execute("""CREATE TEMP TABLE structured_scope_parts(sid VARCHAR,part DATE,carrier DATE,term VARCHAR,
        lo DATE,hi DATE,n BIGINT,pilot_n BIGINT,pure_n BIGINT)""").fetchall()
    for m in months:
        con.read_parquet(str(reader.file(m['outputs']['financial_inputs'])),file_row_number=True).project(
            '* EXCLUDE(file_row_number),file_row_number AS ord').create_view('financial_inputs',replace=True)
        for key in ('amount_delta','repair_amounts'):
            bind_ref(con,reader,key,m['outputs'][key])
        bind_ref(con,reader,'context',reader.json(m['dependencies']['queue'])['outputs']['context'])
        bind_ref(con,reader,'month_gap',m['outputs']['gap_decisions'])
        con.execute("""CREATE OR REPLACE TEMP TABLE pilot_selection AS SELECT DISTINCT security_id,report_period
            FROM month_gap WHERE price_volume_valid AND disposition<>'recovered' AND
            factor IN ('ep','parent_roe_ttm','roa_ttm') AND report_period IS NOT NULL""").fetchall()
        historical_components(con)
        con.execute("""INSERT INTO structured_scope_parts SELECT f.security_id,f.part,f.report_period,
            CASE f.role WHEN 'parent_fy' THEN 'parent_profit' ELSE 'profit' END,min(f.trade_date::DATE),
            max(f.trade_date::DATE),count(*),count_if(f.baseline_pure_profit_day AND t.security_id IS NOT NULL),
            count_if(f.baseline_pure_profit_day)
            FROM month_field_diagnostics f JOIN financial_inputs i ON
            (f.security_id,f.stock_code,f.trade_date,f.report_period)=(i.security_id,i.stock_code,i.trade_date,i.report_period)
            LEFT JOIN frozen_pilot_keys t ON (f.security_id,f.report_period)=(t.security_id,t.report_period)
            WHERE f.needed AND f.amount IS NULL AND f.price_volume_valid AND f.security_id=f.stock_code
              AND f.role IN ('parent_fy','net_fy') AND month(f.part)=12 AND i.kind='general_only'
              AND i.first_disclosure<f.trade_date::DATE AND f.trade_date::DATE-i.report_period BETWEEN 0 AND 250
              AND EXISTS(SELECT 1 FROM month_gap g WHERE (g.security_id,g.stock_code,g.trade_date,g.report_period)=
                (f.security_id,f.stock_code,f.trade_date,f.report_period) AND g.disposition<>'recovered'
                AND (f.role='parent_fy' AND g.factor IN ('ep','parent_roe_ttm') OR f.role='net_fy' AND g.factor='roa_ttm'))
            GROUP BY 1,2,3,4""").fetchall()
    con.execute("""CREATE OR REPLACE TEMP TABLE structured_needs AS SELECT sid,part,carrier,term,max(hi) hi,
        min(lo) lo,sum(n)::BIGINT eligible_component_days,coalesce(sum(pilot_n),0)::BIGINT pilot_days,
        coalesce(sum(pure_n),0)::BIGINT pure_days FROM structured_scope_parts GROUP BY 1,2,3,4""").fetchall()


def reconfirm(con):
    con.execute(f"""CREATE OR REPLACE TEMP TABLE structured_candidates AS WITH dated AS (
        SELECT symbol,period,min(pub) pub,min(member) member FROM structured_dates
        WHERE NOT starts_with(member,'IPO|') GROUP BY symbol,period),
      possibilities AS (
        SELECT k.*,s.pub AS first_pub,p.pub,p.received,p.version_id AS annual_observation,
            m.version_id AS carrier_edition,m.parent AS now_parent,m.net AS now_net,
            p.parent AS observed_parent,p.net AS observed_net,
            CASE k.term WHEN 'parent_profit' THEN p.parent ELSE p.net END amt,
            s.witness AS original_witness,f.url AS original_url,d.member AS carrier_date_witness,
            a.src_member||'@'||a.src_start::VARCHAR AS annual_native,
            c.src_member||'@'||c.src_start::VARCHAR AS carrier_native
        FROM structured_needs k JOIN structured_proofs s ON (s.sid,s.part,s.term)=(k.sid,k.part,k.term)
          AND s.carrier=s.part AND s.template='general_only' AND s.route='printed_current' AND s.pub<k.hi
          AND split_part(s.witness,'|',3)='consolidated' AND split_part(s.witness,'|',4)='ytd'
        JOIN structured_filings f ON f.sid=k.sid AND f.pub=s.pub AND f.sha=split_part(split_part(s.witness,'|',1),'@',1)
          AND f.status='located_fields' AND f.error IS NULL
        JOIN dated initial ON (initial.symbol,initial.period,initial.pub)=(left(k.sid,6),k.part,s.pub)
        JOIN structured_versions p ON (p.sid,p.part)=(k.sid,k.part) AND p.pub>s.pub AND p.pub<k.hi
          AND p.clean AND p.copies=1 AND p.adj=1
        JOIN dated d ON (d.symbol,d.period,d.pub)=(initial.symbol,k.carrier,p.pub)
        JOIN structured_versions m ON (m.sid,m.part,m.pub)=(k.sid,k.carrier,p.pub) AND m.clean AND m.copies=1 AND m.adj=0
        JOIN structured_native a ON a.symbol=d.symbol AND a.part=k.part AND a.parent=p.parent AND a.net=p.net
        JOIN structured_native c ON c.symbol=d.symbol AND c.part=k.carrier AND c.parent=m.parent AND c.net=m.net
        WHERE k.part<k.carrier AND year(k.carrier)=year(k.part)+1 AND month(k.part)=12
        AND NOT EXISTS(SELECT 1 FROM structured_sector_periods z WHERE z.Stkcd=d.symbol AND z.period IN(k.part,k.carrier))
        AND s.amt=CASE k.term WHEN 'parent_profit' THEN p.parent ELSE p.net END
        AND EXISTS(SELECT 1 FROM structured_versions v WHERE (v.sid,v.part,v.pub)=(p.sid,p.part,s.pub)
            AND v.clean AND v.copies=1 AND v.adj=0 AND (v.parent,v.net)=(p.parent,p.net))
        AND NOT EXISTS(SELECT 1 FROM structured_versions v WHERE (v.sid,v.part)=(p.sid,p.part)
            AND (v.pub IS NULL OR v.pub BETWEEN s.pub AND p.pub AND (NOT v.clean OR v.copies<>1 OR
                (v.parent,v.net) IS DISTINCT FROM (p.parent,p.net))))
        AND NOT EXISTS(SELECT 1 FROM structured_decisions x WHERE (x.sid,x.part,x.term)=(k.sid,k.part,k.term)
            AND x.pub BETWEEN s.pub AND p.pub AND (x.amt<>s.amt OR x.decision IN
            ('same_day_disagreement','known_issuer_conflict','accounting_basis_guard','comparative_scope_change','undated_revision')))
        AND NOT EXISTS(SELECT 1 FROM structured_events e WHERE e.security_id=k.sid
            AND (e.stated_period=k.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INTEGER)=year(k.part))
            AND (e.event_day IS NULL OR e.event_day::DATE BETWEEN s.pub AND p.pub)
            AND (nullif(e.AccountingSubjectCode,'') IS NULL OR e.AccountingSubjectCode=
                CASE k.term WHEN 'parent_profit' THEN 'B002000101' ELSE 'B002000000' END)))
        SELECT DISTINCT sid,part,term,pub,amt,carrier,'general_only' AS template,NULL::VARCHAR entity,
            '{ROUTE}' AS route,concat_ws('|',original_witness,original_url,
                'first_pub='||first_pub::VARCHAR,annual_native,annual_observation,
                'carrier='||carrier::VARCHAR,carrier_date_witness,carrier_native,carrier_edition,
                'annual_parent='||observed_parent::VARCHAR,'annual_net='||observed_net::VARCHAR,
                'carrier_parent='||now_parent::VARCHAR,'carrier_net='||now_net::VARCHAR) witness,received,hi AS cutoff
        FROM possibilities""").fetchall()


def _version_gates(con, reader, pins):
    """Run the unmodified V9 decision and expiry rules against every prior candidate for each annual key."""
    from .financial_filing_campaign import date_evidence
    from .ml_complete_evidence import make_intervals
    from .ml_complete_filings import quarter_end
    from .ml_disclosure_evidence import REPAIR,V6,public_rows
    from .style_coverage_sources import TERMS

    hist = reader.json(read(V4)['history'])
    cat = reader.json(hist['dependencies']['catalog'])
    wide = reader.json(cat['dependencies']['wide'])
    con.execute("""CREATE TEMP TABLE target AS SELECT sid,part,term,min(pub) lo,max(cutoff) hi
        FROM structured_candidates GROUP BY 1,2,3;
        CREATE TEMP TABLE candidates AS SELECT d.* EXCLUDE(decision) FROM structured_decisions d
        SEMI JOIN target t USING(sid,part,term);
        INSERT INTO candidates BY NAME SELECT * FROM structured_candidates;
        CREATE TEMP TABLE ps AS SELECT p.*,report_end::DATE AS part,announced_on::DATE AS pub,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM structured_versions_source p
        WHERE EXISTS(SELECT 1 FROM target t WHERE t.sid=p.security_id AND t.part=p.report_end::DATE);
        CREATE TEMP VIEW clean AS SELECT * FROM ps WHERE security_id=stock_code AND copies=1
            AND balance_check='pass' AND current_assets IS NOT NULL AND current_liabilities IS NOT NULL
            AND reported_currency IN ('CNY','unspecified_by_supplier') AND reported_unit IN ('元','unspecified_by_supplier')
            AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND pub>=part;
        CREATE TEMP TABLE same_issuer AS SELECT part,pub FROM ps WHERE false;
        CREATE TEMP VIEW dates AS SELECT * FROM structured_dates WHERE NOT starts_with(member,'IPO|')""").fetchall()
    refs = {'facts':hist['outputs']['facts'],'journal':hist['dependencies']['journal'],
            'guards':reader.json(read(REPAIR)['core'])['outputs']['field_events'],
            'scope_events':reader.json(read(V6)['versions'])['outputs']['comparison_guards']}
    for table,ref in refs.items():
        bind_ref(con,reader,'source_'+table,ref)
        con.execute(f'CREATE TEMP TABLE {table} AS SELECT * FROM source_{table} WHERE security_id IN (SELECT sid FROM target)').fetchall()
    con.execute('CREATE TEMP TABLE events AS FROM structured_events WHERE security_id IN (SELECT sid FROM target)').fetchall()
    for name,table in [('ins','FS_Comins'),('bal','FS_Combas'),('flows','FS_Comscfd')]:
        bind(con,'native_'+name,[reader.file(i['parquet']) for i in wide['parts'][table].values()])
        con.execute(f"""CREATE TEMP TABLE {name} AS SELECT * FROM native_{name} n WHERE n.Typrep='A'
            AND (n.Stkcd,n.Accper::DATE) IN (SELECT left(sid,6),part FROM target)
            QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""").fetchall()
    bind(con,'native_notices',[reader.file(i['parquet']) for i in wide['parts']['AEC_FinResAnn'].values()])
    con.execute("""CREATE TEMP TABLE notices AS SELECT DISTINCT Symbol,try_cast(trim(y) AS INT) yr,
        try_cast(DeclareDate AS DATE) pub FROM native_notices,unnest(string_split(Accper,',')) a(y)
        WHERE Symbol IN (SELECT left(sid,6) FROM target)""").fetchall()
    public_rows(con,[(k,*v) for k,v in TERMS.items()]+[('ordinary_book','parent_equity','FS_Combas','A003112000')],
                'mapping9',dict(term='VARCHAR',field='VARCHAR',table_id='VARCHAR',code='VARCHAR'))
    issuers = {r[0] for r in con.execute('SELECT DISTINCT sid FROM target').fetchall()}
    directory = reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    corrections = [(d['symbol'],quarter_end(d['quarter']),d['announced_on']) for d in directory if d['symbol'] in issuers
                   and d.get('quarter') and date_evidence(d) and d.get('kind') in ('corrected_report','correction_notice')]
    public_rows(con,corrections,'new_revisions',dict(sid='VARCHAR',part='DATE',pub='DATE'))
    make_intervals(con)


def publish_structured(settings, pins, output_root):
    """Publish an immutable, resumable source of new annual field intervals, without updating V9."""
    from .bulk_month import fingerprint
    from .csmar_indicator_history import checkpoint
    from .lake import sha256
    from .market_month import file_reference
    from .locking import exclusive_file_lock
    from .ml_disclosure_evidence import REPAIR,V6
    from .published_experiments import PublicationReader
    from .style_panel import save

    reader = PublicationReader(settings)
    if pins.get('published') is not True:
        raise ValueError('Structured evidence needs a published V9 baseline')
    source_files = ('profit_pilot_structured.py','profit_pilot_queue.py','ml_complete_evidence.py',
                    'ml_complete_opening_roles.py','ml_complete_financial_revenue.py')
    deps = dict(version='profit_pilot_structured_v1',v9_panel=pins['panel'],v9_evidence=pins['evidence'],
                filings=pins['filings'],directory=pins['directory'],history=read(V4)['history'],
                guards=read(REPAIR)['core'],scope_events=read(V6)['versions'],
                engines={n:sha256(Path(__file__).with_name(n)) for n in source_files},
                duckdb=duckdb.__version__,scope='all_eligible_ordinary_missing_annual_profit_components')
    folder = Path(output_root)/'structured'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':1,'memory_limit':'750MB','temp_directory':str(out/'scratch')}) as con:
            structured_candidates(con,reader,pins,expanded=True)
            _version_gates(con,reader,pins)
            con.execute(f"""CREATE TEMP TABLE approved_fy AS SELECT sid,part,term,pub,last_day,amt,route,witness,
                carrier,template,entity,received FROM proofs WHERE route='{ROUTE}'""").fetchall()
            specs = dict(approved_fy='FROM approved_fy ORDER BY sid,part,term,pub',
                         nominations='FROM structured_candidates ORDER BY sid,part,term,pub,carrier,witness',
                         decisions=f"FROM decisions WHERE route='{ROUTE}' ORDER BY sid,part,term,pub,carrier,witness",
                         target_keys='FROM structured_needs ORDER BY sid,part,carrier,term',
                         pilot_keys='FROM frozen_pilot_keys ORDER BY rank')
            outputs = {k:out/(k+'.parquet') for k in specs}
            for key,sql in specs.items():
                save(con,sql,outputs[key])
            n=con.execute('SELECT count(*),count(DISTINCT(sid,part,term)),count(DISTINCT(sid,carrier)) FROM structured_candidates').fetchall()[0]
            a=con.execute('SELECT count(*),count(DISTINCT(sid,part,term)) FROM approved_fy').fetchall()[0]
            return outputs,dict(candidate_events=n[0],candidate_components=n[1],candidate_carriers=n[2],
                                approved_events=a[0],approved_components=a[1],
                                eligibility='field intervals only; sum realized feature coverage on candidate keys separately')
    with exclusive_file_lock(settings.state/'profit-pilot-structured.lock'):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


if __name__=='__main__':
    import json
    from .config import load_settings
    from .ml_complete_queue import RELEASE
    settings = load_settings()
    print(json.dumps(publish_structured(settings,read(RELEASE),settings.reports/'profit_pilot_v1')))
