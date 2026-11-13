"""Read-only V8/V9 audit on immutable candidate partitions, without invoking a builder."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
import json
from decimal import Decimal
from pathlib import Path

import duckdb

from .config import load_settings
from .ml_complete_queue import RELEASE, read
from .ml_coverage_panel import GROUPS
from .ml_coverage_queue import PERIODS, ROLES, SLOTS
from .ml_disclosure_queue import RELEASE as V8
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader


BITS = {name: 1 << i for i, name in enumerate(FEATURE_NAMES)}
BASE_AMOUNTS = {
    'assets': 'assets_end_cny', 'assets_py': 'assets_prior_end_cny', 'equity': 'parent_equity_end_cny',
    'equity_py': 'parent_equity_prior_end_cny', 'liabilities': 'liabilities_end_cny', 'book': 'ordinary_book_cny',
    'income': 'revenue_ytd_cny', 'income_py': 'prior_revenue_ytd_cny', 'ocf': 'operating_cashflow_ytd_cny',
    'net0': 'consolidated_profit_ytd_cny',
}


def future_candidates(con, reader, pins):
    """Find V8 field uses whose amount first appears strictly after the decision cutoff."""
    from .ml_complete_evidence import FIELD
    from .ml_disclosure_queue import V7, month_state, shared
    from .style_cap_panel import PINS as CAP

    old = reader.json(pins['baseline'])
    source = reader.json(pins['local'])['dependencies']['financial']
    snapshots = reader.json(source)['partitions']
    con.read_parquet([str(reader.file(p['file'])) for p in snapshots]).create_view('panda_versions', replace=True)
    terms = ','.join(f"('{term}',p.{field}::DECIMAL(32,2))" for term,field in FIELD.items())
    # Keep adjusted/comparative and ambiguous versions in the time line. Even an
    # unusable observation ends the admissible interval for the preceding original.
    con.execute(f"""CREATE TEMP TABLE observations AS SELECT p.security_id AS sid,p.report_end::DATE AS part,
        p.announced_on::DATE AS pub,v.term,min(v.cny) AS cny,count(*) AS copies,min(p.if_adjusted) AS adjusted,
        min(p.version_id) AS edition, bool_and(p.balance_check='pass' AND p.same_day_contents=1 AND
        p.stock_code=p.security_id AND p.reported_unit IN ('元','unspecified_by_supplier') AND
        p.reported_currency IN ('CNY','unspecified_by_supplier') AND
        p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')) AS usable
        FROM panda_versions p CROSS JOIN LATERAL (VALUES {terms}) v(term,cny)
        GROUP BY 1,2,3,4""").fetchall()
    con.execute("""CREATE TEMP TABLE seen_amounts AS SELECT sid,part,term,cny,min(pub) AS first_seen
        FROM observations WHERE copies=1 AND cny IS NOT NULL GROUP BY ALL;
        CREATE TEMP TABLE original AS WITH timeline AS (
            SELECT *,lead(pub) OVER(PARTITION BY sid,part,term ORDER BY pub) AS next_pub
            FROM observations)
        SELECT t.*,u.first_seen AS appeared_on,u.cny AS future_cny
        FROM timeline t JOIN seen_amounts u USING(sid,part,term)
        WHERE t.copies=1 AND t.usable AND t.adjusted=0 AND t.cny IS NOT NULL AND
        t.next_pub IS NOT NULL AND u.first_seen>t.pub AND u.cny<>t.cny AND NOT EXISTS
        (SELECT 1 FROM observations o WHERE (o.sid,o.part,o.term)=(t.sid,t.part,t.term)
         AND (o.pub IS NULL OR o.pub<=t.pub AND o.copies<>1))""").fetchall()
    # Verify a unique, usable future version; never take a competing same-day update.
    con.execute("""CREATE TEMP TABLE version_pairs AS SELECT o.*,u.edition AS future_edition,
        u.adjusted AS future_adjusted FROM original o JOIN observations u ON
        (u.sid,u.part,u.term,u.pub,u.cny)=(o.sid,o.part,o.term,o.appeared_on,o.future_cny)
        WHERE u.copies=1 AND u.usable""").fetchall()
    bind(con,reader,'book_statement',reader.json(read(CAP)['sources']),'statements')
    pins7 = read(V7)
    prior = reader.json(pins7['panel'])
    prior_states = shared(con,reader,pins7)
    roles_ttm = ('parent0','parent_fy','parent4','net0','net_fy','net4')
    parts = []
    for role, column in BASE_AMOUNTS.items():
        term, offset = ROLES[role]
        if role == 'book':
            # PandaData supplies parent equity. The ordinary-share bridge still
            # needs its own original printed lines even if both amounts coincide.
            term = 'parent_equity'
        parts.append(f"('{role}','{term}',{PERIODS[offset]},f.{column}::DECIMAL(32,2))")
    con.execute("""CREATE TEMP TABLE affected(
        sid VARCHAR, main DATE, part DATE, role VARCHAR, term VARCHAR, asof_pub DATE, until_pub DATE,
        original_cny DECIMAL(32,2), old_cny DECIMAL(32,2), future_pub DATE, edition VARCHAR,
        future_edition VARCHAR, future_adjusted INTEGER, signal DATE, eligible BOOLEAN)""").fetchall()
    for month,ref in sorted(old['months'].items()):
        old_month = reader.json(ref)
        bind(con, reader, 'f', old_month, 'financial_inputs')
        con.execute(f"""INSERT INTO affected SELECT f.security_id,f.report_period,v.part,v.role,v.term,
            p.pub,p.next_pub,p.cny,v.amt,p.appeared_on,p.edition,p.future_edition,p.future_adjusted,
            f.trade_date::DATE,f.price_volume_valid FROM f CROSS JOIN LATERAL (VALUES {','.join(parts)}) v(role,term,part,amt)
            JOIN version_pairs p ON (p.sid,p.part,p.term,p.future_cny)=(f.security_id,v.part,v.term,v.amt)
              AND p.pub<f.trade_date::DATE AND f.trade_date::DATE<=p.next_pub AND f.trade_date::DATE<=p.appeared_on
            WHERE f.first_disclosure<f.trade_date::DATE AND f.report_age_days BETWEEN 0 AND 250""").fetchall()
        # A frozen nonordinary instruments bridge can carry a restated parent balance
        # into BP even when the ordinary amount itself never appears in PandaData.
        con.execute("""INSERT INTO affected SELECT f.security_id,f.report_period,p.part,'book','parent_equity',
            p.pub,p.next_pub,p.cny,f.ordinary_book_cny,p.appeared_on,p.edition,p.future_edition,p.future_adjusted,
            f.trade_date::DATE,f.price_volume_valid FROM f JOIN book_statement s
              ON (s.symbol,s.period)=(left(f.stock_code,6),f.report_period)
            JOIN version_pairs p ON (p.sid,p.part,p.term,p.future_cny)=(f.security_id,f.report_period,'parent_equity',s.parent)
            AND p.pub<f.trade_date::DATE AND f.trade_date::DATE<=p.next_pub AND f.trade_date::DATE<=p.appeared_on
            WHERE s.instruments>0 AND NOT s.conflicting_parent_row AND s.choices=1
            AND s.parent-s.instruments=f.ordinary_book_cny::DECIMAL(32,2) AND
            s.parent=f.parent_equity_end_cny::DECIMAL(32,2) AND s.disclosed=f.first_disclosure
            AND f.report_age_days BETWEEN 0 AND 250 AND f.first_disclosure<f.trade_date::DATE""").fetchall()
        # Reconstruct the V7 roles from frozen states on every row; V8 persisted its
        # changed components in delta. A TTM ingredient qualifies here only if the
        # resulting formula reproduces the actual nonmissing V8 payout numerator.
        month_state(con,reader,prior_states,month,prior['months'][month])
        con.fetchall()
        bind(con,reader,'prior_delta',old_month,'delta')
        ingredients = ','.join(f'coalesce(d.{role},s.{role}) AS {role}' for role in roles_ttm)
        con.execute(f"""CREATE OR REPLACE TEMP TABLE g AS SELECT s.ord,s.security_id,s.report_period,
            s.signal_day,s.price_volume_valid,s.timely,{ingredients},
            f.parent_profit_ttm_cny AS parent_total,f.consolidated_profit_ttm_cny AS net_total
            FROM scored s JOIN f ON s.ord=f.file_row_number AND (s.security_id,s.stock_code,s.trade_date)=
              (f.security_id,f.stock_code,f.trade_date) LEFT JOIN prior_delta d
            ON (d.ord,d.security_id,d.trade_date)=(s.ord,s.security_id,s.trade_date)""").fetchall()
        totals = {}
        for family in ('parent','net'):
            total = f'CASE WHEN month(g.report_period)=12 THEN g.{family}0 ELSE g.{family}0+g.{family}_fy-g.{family}4 END'
            totals[family] = f'abs(g.{family}_total-({total}))<0.005'
        # ttm_net0 is kept distinct from the separately published cash denominator net0.
        slots = ','.join(f"('{key}','{ROLES[key][0]}',{PERIODS[ROLES[key][1]]},g.{key}::DECIMAL(32,2))"
                         for key in roles_ttm)
        con.execute(f"""INSERT INTO affected SELECT g.security_id,g.report_period,v.part,
            CASE WHEN v.role='net0' THEN 'ttm_net0' ELSE v.role END,v.term,p.pub,
            p.next_pub,p.cny,v.amt,p.appeared_on,p.edition,p.future_edition,p.future_adjusted,g.signal_day,
            g.price_volume_valid FROM g CROSS JOIN LATERAL(VALUES {slots}) v(role,term,part,amt)
            JOIN version_pairs p ON (p.sid,p.part,p.term,p.future_cny)=(g.security_id,v.part,v.term,v.amt)
            AND p.pub<g.signal_day AND g.signal_day<=p.next_pub AND g.signal_day<=p.appeared_on
            WHERE g.timely AND (month(g.report_period)<>12 OR v.role IN ('net0','parent0')) AND
            (v.term='parent_profit' AND ({totals['parent']}) OR v.term='profit' AND ({totals['net']}))""").fetchall()
    con.execute('CREATE OR REPLACE TEMP TABLE affected AS SELECT DISTINCT * FROM affected').fetchall()
    return old,source


def original_documents(reader,pins,targets):
    """Resolve only hash-pinned local PDFs for the requested issuer, period and publication day."""
    from .bulk_month import fingerprint
    from .financial_filing_campaign import date_evidence
    from .ml_complete_filings import quarter_end
    from .ml_coverage_queue import V5
    from .ml_disclosure_evidence import FINANCIAL_CORE
    from .ml_disclosure_queue import V7

    selected = {}
    core = reader.json(read(FINANCIAL_CORE)['core'])
    documents = reader.json(core['dependencies']['evidence']['documents'])['files']
    v8_filings = reader.json(read(V8)['filings'])
    batches = [documents,reader.json(v8_filings['outputs']['filings'])['documents'],
               reader.json(read(V7)['collection'])['documents'],reader.json(read(V7)['basis'])['documents'],
               reader.json(read(V5)['documents'])['documents'],
               reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']]
    repair_sources=pins.get('old_value_targets') or pins.get('repair_sources')
    if repair_sources:
        source=reader.json(repair_sources)
        if source.get('outputs'):
            source=reader.json(source['outputs']['directory'])
        if source['baseline']!=pins['baseline'] or source['directory']!=pins['directory']:
            raise ValueError('Targeted original list belongs to a different baseline or directory')
        batches.append([x for target in source['targets'] for x in target['documents']])
    storage = reader.settings.raw/'official_filings'/'ml_complete_v9'
    for batch in batches:
        for item in batch:
            correction=item.get('kind')=='correction_notice' and item.get('repair_target_part')
            if not correction and (item.get('kind') not in ('report','corrected_report') or not item.get('quarter')):
                continue
            key = item['symbol'],item['repair_target_part'] if correction else str(quarter_end(item['quarter'])),item['announced_on']
            if (key not in targets or not date_evidence(item)
                    or any(s in item.get('title','') for s in ('摘要','英文','报告正文'))):
                continue
            ref = item.get('document')
            if ref is None and item.get('file') and item.get('sha256'):
                ref = dict(path=item['file'],sha256=item['sha256'])
            url_key = fingerprint([item['symbol'],item['announced_on'],item['url']])
            if ref is None:
                index = storage/'pdf_by_url'/url_key[:2]/(url_key+'.json')
                if index.exists():
                    record = read(index)
                    if record.get('url')==item['url']:
                        ref = record.get('document')
            if ref is None:
                for path in sorted((storage/'documents').glob('*/receipts/'+url_key[:2]+'/'+url_key+'.json')):
                    record = read(path)
                    if (record.get('sid'),record.get('pub'),record.get('url'))==(item['symbol'],item['announced_on'],item['url']):
                        ref = record.get('document')
                        if ref:
                            break
            destination = selected.setdefault(key,{})
            if item['url'] not in destination or ref:
                destination[item['url']] = dict(item,document=ref)
    return selected


def local_currency_witness(reader, item, candidates):
    """Find a preceding, issuer-verified annual/interim statement explicitly reported in CNY under CAS."""
    import fitz
    from .financial_disclosure import compact
    from .financial_repair_pages import issuer_proof
    from .ml_complete_layouts import cash_basis
    import re

    for (sid,_,day),items in sorted(candidates.items(),key=lambda pair:pair[0][2],reverse=True):
        if sid!=item['symbol'] or day>=item['announced_on']:
            continue
        for candidate in items.values():
            ref=candidate.get('document')
            if not ref:
                continue
            with fitz.open(reader.file(ref)) as pdf:
                if not issuer_proof(pdf,candidate,True):
                    continue
                for page in pdf:
                    txt=compact(page.get_text(sort=True))
                    if (cash_basis(txt) or re.search(r'本公司.{0,18}(?:记账本位币为人民币|以人民币为记账本位币)',txt)):
                        body=''.join(compact(pg.get_text()) for pg in pdf)
                        if re.search(r'按照.{0,25}企业会计准则|遵循.{0,10}企业会计准则',body):
                            if not re.search(r'本(?:公司|集团)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',body):
                                return day,ref['sha256'],dict(sid=sid,pub=day,part=candidate['quarter'],
                                    document=ref,url=candidate['url'],status='prior_currency_and_cas',page=page.number+1)
    return None


def verified_future_rows(con, reader, pins):
    """Create future_review for each affected key/field/day and return the actual source receipts."""
    from .ml_complete_filings import parse_file,quarter_end
    from .ml_coverage_filings import earlier_basis

    future_candidates(con, reader, pins)
    keys = {(sid,str(part),str(pub)) for sid,part,pub in con.execute(
        'SELECT DISTINCT sid,part,asof_pub FROM affected').fetchall()}
    documents = original_documents(reader,pins,keys)
    issuers = {k[0] for k in keys}
    directory = reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    basis_keys = {(x['symbol'],str(quarter_end(x['quarter'])),x['announced_on']) for x in directory
                  if x['symbol'] in issuers and x.get('kind')=='report' and x.get('quarter','') and
                  x['quarter'].endswith(('q2','q4'))}
    basis_documents = original_documents(reader,pins,basis_keys)
    prior = defaultdict(list)
    for sid,day,ref in earlier_basis(reader):
        prior[sid].append((day,ref))
    original_rows = []
    manifest = []
    for key in sorted(keys):
        for url,item in sorted(documents.get(key,{}).items()):
            ref = item.get('document')
            record = dict(sid=key[0],part=key[1],pub=key[2],url=url,document=ref,status='original_not_local')
            manifest.append(record)
            if not ref:
                continue
            if not any(day<item['announced_on'] for day,_ in prior[key[0]]):
                earlier = local_currency_witness(reader,item,basis_documents)
                if earlier:
                    day,digest,basis_record = earlier
                    prior[key[0]].append((day,digest))
                    manifest.append(basis_record)
            cells,status,_ = parse_file(reader.file(ref),dict(item,sha256=ref['sha256']),prior[key[0]],alternate=True)
            record['status'] = status
            for cell in cells:
                term = cell['term']
                basis = 'instant' if term in ('assets','liabilities','parent_equity','ordinary_book') else 'ytd'
                side = 'correction_after' if item.get('kind')=='correction_notice' else 'current'
                if (cell['part']!=key[1] or cell['side']!=side or cell['scope']!='consolidated'
                        or cell['period_basis']!=basis or cell['unit']!='元'):
                    continue
                if side=='correction_after' and (cell.get('basis')!='signed_correction' or
                        cell.get('carrier_period')!=cell['part'] or cell.get('before') is None):
                    continue
                amount = Decimal(cell['amt'])
                if amount != amount.quantize(Decimal('.01')):
                    continue
                original_rows.append((*key,term,amount,ref['sha256'],cell['page'],cell['unit'],basis,cell['basis'],url))
    con.execute("""CREATE TEMP TABLE original_cells(sid VARCHAR,part DATE,pub DATE,term VARCHAR,cny DECIMAL(32,2),
        sha VARCHAR,page INTEGER,unit VARCHAR,period_basis VARCHAR,scope_witness VARCHAR,url VARCHAR)""").fetchall()
    if original_rows:
        con.executemany('INSERT INTO original_cells VALUES (?,?,?,?,?,?,?,?,?,?,?)',original_rows)
    con.execute("""CREATE TEMP TABLE certified AS SELECT sid,part,pub,term,min(cny) cny,
        string_agg(DISTINCT sha||'@'||page||'|'||unit||'|consolidated|'||period_basis||'|'||scope_witness,
                   ';' ORDER BY sha||'@'||page||'|'||unit||'|consolidated|'||period_basis||'|'||scope_witness) proof,
        min(url) url FROM original_cells GROUP BY 1,2,3,4 HAVING count(DISTINCT cny)=1;
        CREATE TEMP TABLE future_review AS SELECT a.sid security_id,a.main report_period,a.part,a.role,
        CASE WHEN a.role='book' THEN 'ordinary_book' ELSE a.term END term,a.old_cny old_amount,
        CASE WHEN c.cny=a.original_cny THEN CASE WHEN a.role='book' THEN b.cny ELSE c.cny END END AS verified_amount,
        CASE WHEN c.cny IS NULL THEN 'original_unavailable_or_unresolved' WHEN c.cny<>a.original_cny THEN 'original_disagrees_with_panda'
        WHEN a.role='book' AND b.cny IS NULL AND NOT EXISTS
          (SELECT 1 FROM book_statement s JOIN version_pairs vp ON vp.sid=a.sid AND vp.part=a.part
             AND vp.term='parent_equity' AND vp.pub=a.asof_pub AND vp.edition=a.edition
             AND vp.future_edition=a.future_edition AND s.parent=vp.future_cny
           WHERE s.symbol=left(a.sid,6) AND s.period=a.part AND s.disclosed=a.asof_pub
             AND NOT s.conflicting_parent_row AND s.choices=1
             AND (s.parent-s.instruments=a.old_cny OR s.displayed_ordinary=a.old_cny
                  AND s.parent=a.old_cny)) THEN 'ordinary_book_bridge_unresolved'
        WHEN a.role='book' AND b.cny IS NULL THEN 'future_parent_in_ordinary_book_bridge'
        WHEN a.role='book' AND a.old_cny=b.cny THEN 'ordinary_book_unchanged'
        ELSE 'original_and_same_day_supplier' END AS decision,
        a.asof_pub public_day,a.until_pub valid_through,a.future_pub,a.edition,a.future_edition,
        a.future_adjusted,a.signal trade_date,a.eligible price_volume_valid,c.proof field_proof,b.proof book_proof,c.url,
        a.term underlying_term,a.original_cny original_supplier_cny FROM affected a
        LEFT JOIN certified c ON (c.sid,c.part,c.pub,c.term)=(a.sid,a.part,a.asof_pub,a.term)
        LEFT JOIN certified b ON a.role='book' AND (b.sid,b.part,b.pub,b.term)=(a.sid,a.part,a.asof_pub,'ordinary_book')""").fetchall()
    con.execute("""CREATE TEMP TABLE repair_source_summary AS
        SELECT decision,count(*) AS field_days,count(DISTINCT(security_id,trade_date)) AS security_days,
        count(DISTINCT security_id) AS issuers FROM future_review GROUP BY 1""").fetchall()
    return manifest


def mask(alias):
    return '+'.join(f'CASE WHEN isfinite({alias}.{col}) THEN 0 ELSE {BITS[key]} END'
                    for key, col in FEATURE_NAMES.items())


def bind(con, reader, alias, manifest, output):
    path = reader.file(manifest['outputs'][output])
    con.read_parquet(str(path), file_row_number=True).create_view(alias, replace=True)


def count(con, query):
    return con.execute(query).fetchall()[0][0]


def check_repair_fallbacks(con):
    """Audit earlier-available TTM candidates against the corrected component's own interval."""
    slots = []
    for factor,term in [('ep','parent_profit'),('parent_roe_ttm','parent_profit'),('roa_ttm','profit')]:
        period = f'b.{factor}_back_period'
        previous = f"last_day({period}-INTERVAL '1 year')::DATE"
        fiscal = f'make_date(year({period})-1,12,31)'
        roles = [('current_ytd',term,period),('previous_ytd',term,previous),('previous_fy',term,fiscal)]
        if factor!='ep':
            balance='parent_equity' if factor=='parent_roe_ttm' else 'assets'
            roles.extend([('current_end',balance,period),('previous_end',balance,previous)])
        for role,field,part in roles:
            if role in ('previous_ytd','previous_fy'):
                part=f'CASE WHEN month({period})<>12 THEN {part} END'
            slots.append(f"('{factor}','{role}','{field}',{part},{period},b.{factor}_back_tick,b.{factor}_back_value)")
    row = con.execute(f"""WITH risk AS (
        SELECT DISTINCT security_id AS sid,part,term,public_day AS pub,valid_through AS cutoff,
            concat_ws('|',field_proof,book_proof,edition,future_edition,url) witness FROM independent9
        WHERE decision IN ('original_and_same_day_supplier','future_parent_in_ordinary_book_bridge')
          AND old_amount IS DISTINCT FROM verified_amount
        UNION ALL SELECT sid,part,term,pub,last_day,witness FROM signed9
        WHERE replaced_amount IS DISTINCT FROM amt),
        bounds AS (SELECT min(trade_date)::DATE lo,max(trade_date)::DATE hi FROM stage_ttm_fallbacks),
        relevant AS (SELECT r.* FROM risk r JOIN bounds b ON r.pub<b.hi AND r.cutoff>=b.lo),
        earlier AS (SELECT * FROM stage_ttm_fallbacks b WHERE EXISTS
            (SELECT 1 FROM relevant r WHERE r.sid=b.security_id AND r.pub<b.trade_date::DATE AND r.cutoff>=b.trade_date::DATE)
            AND (ep_back_value IS NOT NULL OR parent_roe_ttm_back_value IS NOT NULL OR roa_ttm_back_value IS NOT NULL))
        SELECT b.security_id,b.trade_date,x.factor,x.back_period,x.back_tick,x.role,x.part,x.term,r.pub,r.cutoff,r.witness
        FROM earlier b CROSS JOIN LATERAL(VALUES {','.join(slots)}) x(factor,role,term,part,back_period,back_tick,value)
        JOIN relevant r ON (r.sid,r.part,r.term)=(b.security_id,x.part,x.term)
        AND r.pub<b.trade_date::DATE AND b.trade_date::DATE<=r.cutoff WHERE x.value IS NOT NULL
        ORDER BY b.trade_date,b.security_id,x.factor,x.part,x.role LIMIT 1""").fetchall()
    if row:
        raise ValueError('Review the earlier TTM component and its source before publishing: '+str(row[0]))


def check(con, query, message):
    rows = con.execute(query + ' LIMIT 1').fetchall()
    if rows:
        raise ValueError(f'{message}: {rows[0]}')


def transitions(con, month, repaired=False):
    # Compute missing sets directly by file position; compare the ledger on both axes.
    choices = ','.join(f"('{key}',{bit})" for key, bit in BITS.items())
    changed = ' OR '.join(f'(b.{col} IS NOT NULL AND a.{col} IS DISTINCT FROM b.{col})'
                          for col in (*FEATURE_NAMES.values(), 'loss_flag'))
    revised = '+'.join(f'CASE WHEN isfinite(b.{col}) AND isfinite(a.{col}) AND b.{col}<>a.{col} '
                       f'THEN {BITS[key]} ELSE 0 END' for key,col in FEATURE_NAMES.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE pairs AS SELECT a.file_row_number AS ord,
        a.security_id,a.stock_code,a.trade_date,a.price_volume_valid,{mask('b')} AS before_mask,
        {mask('a')} AS after_mask,({changed}) AS changed_value,({revised}) AS revised_mask,
        (a.security_id,a.stock_code,a.trade_date,a.price_volume_valid) IS DISTINCT FROM
        (b.security_id,b.stock_code,b.trade_date,b.price_volume_valid) AS changed_key
        FROM new_f a FULL JOIN old_f b USING(file_row_number)""").fetchall()
    unsupported = '' if repaired else 'OR changed_value'
    check(con, f"""SELECT ord FROM pairs WHERE changed_key {unsupported} OR ord IS NULL
        OR security_id IS NULL OR trade_date IS NULL OR price_volume_valid IS NULL""", month+' V8 identity/value')
    if repaired:
        check(con, f"""SELECT b.file_row_number FROM old_f b FULL JOIN stage_f a USING(file_row_number)
            WHERE a.file_row_number IS NULL OR b.file_row_number IS NULL OR
            (a.security_id,a.stock_code,a.trade_date,a.price_volume_valid) IS DISTINCT FROM
            (b.security_id,b.stock_code,b.trade_date,b.price_volume_valid) OR {changed}""",
            month+' pre-repair baseline')
        vals=','.join(f"('{key}',a.{col},s.{col},b.{col})" for key,col in FEATURE_NAMES.items())
        check(con,f"""WITH expected AS (SELECT a.file_row_number AS ord,v.* FROM new_f a JOIN stage_f s
            USING(file_row_number) JOIN old_f b USING(file_row_number) CROSS JOIN LATERAL
            (VALUES {vals}) v(factor,new_amt,stage_amt,baseline_amt) WHERE v.new_amt IS DISTINCT FROM v.stage_amt)
            SELECT coalesce(e.ord,c.ord),coalesce(e.factor,c.factor) FROM expected e FULL JOIN changes c USING(ord,factor)
            WHERE e.ord IS NULL OR c.ord IS NULL OR (e.new_amt,e.stage_amt,e.baseline_amt)
            IS DISTINCT FROM (c.new,c.old,c.baseline)""",month+' unaccounted correction')
        check(con,'SELECT ord,factor FROM changes GROUP BY ALL HAVING count(*)<>1',month+' duplicate correction')
        check(con,"""SELECT a.file_row_number FROM new_f a JOIN stage_f s USING(file_row_number)
            LEFT JOIN fixes x ON x.ord=a.file_row_number AND x.role='net0'
            WHERE a.loss_flag IS DISTINCT FROM CASE WHEN x.ord IS NULL THEN s.loss_flag ELSE x.new_cny<0 END""",
            month+' repaired loss flag')
    check(con, 'SELECT security_id,trade_date FROM pairs GROUP BY ALL HAVING count(*)<>1', month+' duplicate')
    check(con, f"""WITH expected AS (SELECT p.*,v.factor,v.bit FROM pairs p
        CROSS JOIN (VALUES {choices}) v(factor,bit) WHERE (before_mask | after_mask) & bit <> 0)
        SELECT coalesce(e.ord,g.ord),coalesce(e.factor,g.factor) FROM expected e
        FULL JOIN gaps g USING(ord,factor) WHERE e.ord IS NULL OR g.ord IS NULL OR
        (e.security_id,e.stock_code,e.trade_date,e.price_volume_valid,e.before_mask) IS DISTINCT FROM
        (g.security_id,g.stock_code,g.trade_date,g.price_volume_valid,g.mask) OR
        nullif(trim(g.reason),'') IS NULL OR g.disposition IS NULL OR g.disposition NOT IN
        ('recovered','formula_undefined','scope_incomparable','not_public','external_source_blocked','evidence_unresolved') OR
        ((e.after_mask & e.bit)=0) IS DISTINCT FROM (g.disposition='recovered') OR
        (g.reason='recovered') IS DISTINCT FROM (g.disposition='recovered')""", month+' gap membership')
    check(con, 'SELECT ord,factor FROM gaps GROUP BY ALL HAVING count(*)<>1', month+' duplicate gap')
    check(con, """SELECT p.ord FROM pairs p FULL JOIN gap_context g USING(ord)
        WHERE (coalesce(p.before_mask,0)>0 OR g.ord IS NOT NULL) AND
        (p.security_id,p.stock_code,p.trade_date,p.price_volume_valid,p.before_mask) IS DISTINCT FROM
        (g.security_id,g.stock_code,g.trade_date,g.price_volume_valid,g.mask)""", month+' queue mask')
    check(con, 'SELECT ord FROM gap_context GROUP BY 1 HAVING count(*)<>1', month+' duplicate queue key')
    return con.execute("""WITH limits AS (SELECT ord,
        bool_or(disposition IN ('formula_undefined','scope_incomparable','not_public')) AS hard
        FROM gaps GROUP BY ord)
        SELECT before_mask,after_mask,coalesce(hard,false),count(*),count_if(price_volume_valid),revised_mask
        FROM pairs LEFT JOIN limits USING(ord) GROUP BY 1,2,3,6""").fetchall()


def check_coverage(rows, published, month, repaired):
    """Reproduce all change counts, including exits hidden by positive net growth."""
    metrics = ('denominator','before','after','added','exited','corrected','unchanged','net')
    actual = {}
    for pool in ('all','price_volume'):
        for group,members in GROUPS.items():
            bits = sum(BITS[k] for k in members)
            counts = dict.fromkeys(metrics,0)
            for before,after,_,n,e,changed in rows:
                n = n if pool=='all' else (e or 0)
                old_ok,new_ok = before & bits == 0,after & bits == 0
                counts['denominator'] += n
                counts['before'] += n*old_ok
                counts['after'] += n*new_ok
                counts['added'] += n*(new_ok and not old_ok)
                counts['exited'] += n*(old_ok and not new_ok)
                if old_ok and new_ok:
                    counts['corrected' if changed & bits else 'unchanged'] += n
            counts['net'] = counts['added']-counts['exited']
            actual[pool,group] = counts
    keys = [(row['pool'],row['factor']) for row in published]
    if set(keys)!=actual.keys() or len(keys)!=len(actual):
        raise ValueError(month+' coverage group membership')
    for key,row in zip(keys,published):
        for field in metrics:
            if not repaired and field in ('corrected','unchanged') and field not in row:
                continue
            if row.get(field)!=actual[key].get(field,0):
                raise ValueError(f'{month} {key} coverage {field}')
    return actual


def check_fallback_values(con, month):
    """The optional signature, original amounts and effective dates follow the chosen older report."""
    identity = '(a.security_id,a.stock_code,a.trade_date)'
    for target in ('inputs','new_f','prior_fallbacks'):
        check(con,f"""SELECT coalesce(a.file_row_number,f.file_row_number) FROM fallbacks a
            FULL JOIN {target} f USING(file_row_number) WHERE a.file_row_number IS NULL OR f.file_row_number IS NULL
            OR {identity} IS DISTINCT FROM (f.security_id,f.stock_code,f.trade_date)""",month+' fallback identity')
    for factor in ('ep','parent_roe_ttm','roa_ttm'):
        col = FEATURE_NAMES[factor]
        cols = [c for c in con.table('fallbacks').columns if c.startswith(factor+'_') and c!=factor+'_with_fallback']
        checks = ' OR '.join(f'a.{c} IS DISTINCT FROM CASE WHEN f.{col} IS NULL THEN b.{c} END' for c in cols)
        check(con,f"""SELECT a.stock_code,a.trade_date FROM fallbacks a JOIN new_f f USING(file_row_number)
            JOIN prior_fallbacks b USING(file_row_number) JOIN inputs i USING(file_row_number)
            WHERE {checks} OR a.{factor}_with_fallback IS DISTINCT FROM coalesce(f.{col},a.{factor}_back_value)
            OR a.{factor}_back_value IS NOT NULL AND (a.report_period IS DISTINCT FROM i.report_period OR
                (a.{factor}_back_period IN (last_day(i.report_period-INTERVAL '3 months'),
                 last_day(i.report_period-INTERVAL '6 months')) AND a.{factor}_back_disclosed>=a.{factor}_back_period
                 AND a.{factor}_back_disclosed<a.{factor}_back_tick AND a.{factor}_back_tick<=a.trade_date::DATE
                 AND a.{factor}_age_days=a.trade_date::DATE-a.{factor}_back_period
                 AND a.{factor}_age_days BETWEEN 0 AND 250
                 AND a.{factor}_lag_days=i.report_period-a.{factor}_back_period) IS NOT TRUE)""",
            month+' '+factor+' fallback dates or values')


def check_fix_sources(con, month):
    """Match every repaired field and quarantine to a dated independent or signed receipt."""
    check(con,"""SELECT coalesce(s.file_row_number,a.file_row_number) FROM stage_inputs_audit s FULL JOIN inputs a
        USING(file_row_number) WHERE s.file_row_number IS NULL OR a.file_row_number IS NULL OR
        (s.security_id,s.stock_code,s.trade_date,s.report_period,s.first_disclosure,s.price_volume_valid,
        s.vendor_positive_market_cap_cny) IS DISTINCT FROM
        (a.security_id,a.stock_code,a.trade_date,a.report_period,a.first_disclosure,a.price_volume_valid,
        a.vendor_positive_market_cap_cny)""",month+' repair amount identity')
    direct = ','.join(f"('{role}',s.{name}::DECIMAL(32,2),a.{name}::DECIMAL(32,2))"
                      for role,name in BASE_AMOUNTS.items())
    con.execute(f"""CREATE OR REPLACE TEMP VIEW direct_fields AS SELECT s.file_row_number ord,s.security_id,
        s.stock_code,s.trade_date,s.report_period,s.first_disclosure,v.* FROM stage_inputs_audit s
        JOIN inputs a USING(file_row_number) CROSS JOIN LATERAL(VALUES {direct}) v(role,old_cny,new_cny)""")
    roles = {**ROLES,'ttm_net0':('profit','cur')}
    slots = ','.join(f"('{role}','{term}',{PERIODS[offset]})" for role,(term,offset) in roles.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE expected_fix AS WITH dated AS (
        SELECT s.file_row_number ord,s.security_id,s.stock_code,s.trade_date,s.report_period,
        s.first_disclosure,x.role,x.term,x.part FROM stage_inputs_audit s
        CROSS JOIN LATERAL(VALUES {slots}) x(role,term,part)
        WHERE s.first_disclosure<s.trade_date::DATE AND s.trade_date::DATE-s.report_period BETWEEN 0 AND 250
        AND (month(s.report_period)<>12 OR x.role NOT IN ('net_fy','net4','parent_fy','parent4'))),
        receipt AS (
        SELECT s.ord,s.role,v.old_amount AS old_cny,v.verified_amount AS new_cny,v.public_day pub,
            v.valid_through cutoff,v.field_proof AS witness FROM dated s JOIN independent9 v
          ON (s.security_id,s.trade_date,s.report_period,s.role,s.term,s.part)=
             (v.security_id,v.trade_date,v.report_period,v.role,v.term,v.part)
        LEFT JOIN direct_fields d ON (d.ord,d.role)=(s.ord,s.role)
        WHERE (d.ord IS NULL OR v.old_amount=d.old_cny)
          AND v.public_day<s.trade_date::DATE AND v.valid_through>=s.trade_date::DATE
          AND v.old_amount IS DISTINCT FROM v.verified_amount AND nullif(v.field_proof,'') IS NOT NULL
          AND nullif(v.url,'') IS NOT NULL AND ((v.decision='original_and_same_day_supplier'
            AND v.verified_amount IS NOT NULL AND (v.role<>'book' OR nullif(v.book_proof,'') IS NOT NULL))
            OR (v.decision='future_parent_in_ordinary_book_bridge' AND v.role='book' AND v.verified_amount IS NULL))
        UNION ALL SELECT s.ord,s.role,v.replaced_amount,v.amt,v.pub,v.last_day,v.witness
          FROM dated s JOIN signed9 v ON (s.security_id,s.report_period,s.part,s.term)=(v.sid,v.part,v.part,v.term)
          JOIN direct_fields d ON (d.ord,d.role)=(s.ord,s.role)
          WHERE v.replaced_amount=d.old_cny AND v.pub<s.trade_date::DATE AND v.last_day>=s.trade_date::DATE
            AND nullif(v.witness,'') IS NOT NULL AND v.amt IS NOT NULL AND v.amt<>v.replaced_amount),
        with_ttm AS (SELECT * FROM receipt UNION ALL
          SELECT p.ord,'ttm_net0',p.old_cny,p.new_cny,p.pub,p.cutoff,p.witness FROM receipt p JOIN audited_money m USING(ord)
          WHERE p.role='net0' AND p.old_cny=m.old_net0::DECIMAL(32,2))
        SELECT ord,role,min(old_cny) old_cny,min(new_cny) new_cny,max(pub) pub,min(cutoff) cutoff,
            count(DISTINCT old_cny) old_choices,count(DISTINCT new_cny) new_choices,
            list(DISTINCT witness) proofs FROM with_ttm GROUP BY 1,2""")
    check(con,"""SELECT coalesce(e.ord,x.ord),coalesce(e.role,x.role) FROM expected_fix e FULL JOIN fixes x USING(ord,role)
        LEFT JOIN stage_inputs_audit s ON s.file_row_number=x.ord WHERE e.ord IS NULL OR x.ord IS NULL
        OR (e.old_cny,e.new_cny,e.pub,e.cutoff) IS DISTINCT FROM (x.old_cny,x.new_cny,x.pub,x.cutoff)
        OR e.old_choices<>1 OR e.new_choices>1 OR nullif(x.witness,'') IS NULL
        OR EXISTS(SELECT 1 FROM unnest(e.proofs) p(w) WHERE NOT contains(x.witness,p.w))
        OR (x.security_id,x.stock_code,x.trade_date,x.report_period) IS DISTINCT FROM
           (s.security_id,s.stock_code,s.trade_date,s.report_period)""",month+' original evidence for repair')
    check(con,'SELECT ord,role FROM fixes GROUP BY ALL HAVING count(*)<>1',month+' duplicate field repair')
    check(con,"""SELECT d.ord,d.role FROM direct_fields d LEFT JOIN fixes x USING(ord,role)
        WHERE d.new_cny IS DISTINCT FROM CASE WHEN x.ord IS NULL THEN d.old_cny ELSE x.new_cny END""",
        month+' applied original amount')
    check(con,"""SELECT c.ord,c.factor FROM changes c JOIN new_f f ON c.ord=f.file_row_number
        JOIN inputs i ON c.ord=i.file_row_number WHERE (c.security_id,c.stock_code,c.trade_date,c.price_volume_valid,c.report_period)
        IS DISTINCT FROM (f.security_id,f.stock_code,f.trade_date,f.price_volume_valid,i.report_period)""",month+' correction identity')
    # A factor is affected only by its own ingredients. Cash-flow net income and TTM net0 may differ.
    affected = ','.join(f"('{k}','{('ttm_net0' if k=='roa_ttm' and role=='net0' else role)}')"
                        for k,parts in SLOTS.items() for role in parts)
    check(con,f"""SELECT c.ord,c.factor FROM changes c WHERE NOT EXISTS (SELECT 1 FROM fixes x
        JOIN (VALUES {affected}) deps(factor,role) ON x.role=deps.role
        WHERE x.ord=c.ord AND deps.factor=c.factor)""",month+' unrelated factor correction')
    check_repaired_earnings(con,month)
    check_repaired_features(con,month,affected)


def check_repaired_earnings(con, month):
    # Check the signed movement independently from the builder's recomputation of the full TTM.
    # When the frozen inputs cannot reproduce the old total to a cent, its corrected value is unknown.
    for family,column in [('parent','parent_profit_ttm_cny'),('net','consolidated_profit_ttm_cny')]:
        current = 'ttm_net0' if family=='net' else 'parent0'
        annual,previous = family+'_fy',family+'4'
        original = (f'CASE WHEN month(s.report_period)=12 THEN m.old_{family}0 '
                    f'ELSE m.old_{family}0+m.old_{annual}-m.old_{previous} END')
        check(con,f"""WITH flow AS (SELECT ord,count(*) n,count(new_cny) resolved,
                sum(CASE WHEN role='{previous}' THEN old_cny-new_cny ELSE new_cny-old_cny END) movement
                FROM fixes WHERE role IN ('{current}','{annual}','{previous}') GROUP BY ord),
            expected AS (SELECT s.file_row_number,s.{column} old_total,s.{column} + f.movement AS updated,
                f.n,f.resolved,({original}) AS reproduced,a.{column} AS published
                FROM stage_inputs_audit s JOIN inputs a USING(file_row_number) LEFT JOIN flow f ON f.ord=s.file_row_number
                LEFT JOIN audited_money m ON m.ord=s.file_row_number)
            SELECT file_row_number FROM expected WHERE
                CASE WHEN n IS NULL THEN published IS DISTINCT FROM old_total
                     WHEN old_total IS NULL OR reproduced IS NULL OR n<>resolved OR
                          old_total::DECIMAL(32,2)<>reproduced::DECIMAL(32,2) THEN published IS NOT NULL
                     ELSE published IS NULL OR NOT isfinite(published) OR abs(published-updated)>.005 END""",
            month+' '+family+' corrected TTM')


def check_repaired_features(con, month, roles):
    # Recompute every exposed pre-existing factor using the published corrected inputs.
    # A quarantined component makes its dependent value NULL. Positive endpoints are required for ROE/ROA.
    formulas = dict(bp='i.ordinary_book_cny/nullif(i.vendor_positive_market_cap_cny,0)',
        ep='i.parent_profit_ttm_cny/nullif(i.vendor_positive_market_cap_cny,0)',
        parent_roe_ttm='CASE WHEN i.parent_equity_end_cny>0 AND i.parent_equity_prior_end_cny>0 '
            'THEN 2*i.parent_profit_ttm_cny/(i.parent_equity_end_cny+i.parent_equity_prior_end_cny) END',
        roa_ttm='CASE WHEN i.assets_end_cny>0 AND i.assets_prior_end_cny>0 THEN '
            '2*i.consolidated_profit_ttm_cny/(i.assets_end_cny+i.assets_prior_end_cny) END',
        leverage='CASE WHEN i.assets_end_cny>0 AND i.liabilities_end_cny>=0 THEN i.liabilities_end_cny/i.assets_end_cny END',
        cash_profit='i.operating_cashflow_ytd_cny/nullif(abs(i.consolidated_profit_ytd_cny),0)',
        revenue_yoy='(i.revenue_ytd_cny-i.prior_revenue_ytd_cny)/nullif(abs(i.prior_revenue_ytd_cny),0)')
    values = ','.join(f"('{factor}',s.{FEATURE_NAMES[factor]},a.{FEATURE_NAMES[factor]},({formula}))"
                      for factor,formula in formulas.items())
    check(con,f"""WITH exposed AS (SELECT DISTINCT x.ord,d.factor FROM fixes x
            JOIN (VALUES {roles}) d(factor,role) USING(role))
        SELECT e.ord,e.factor FROM exposed e JOIN new_f a ON e.ord=a.file_row_number
        JOIN stage_f s USING(file_row_number) JOIN inputs i USING(file_row_number)
        CROSS JOIN LATERAL(VALUES {values}) v(factor,prior,value,formula) WHERE v.factor=e.factor AND
        (v.prior IS NULL AND v.value IS NOT NULL OR v.prior IS NOT NULL AND
         ((v.value IS NULL)<>(v.formula IS NULL) OR v.value IS NOT NULL AND
          (NOT isfinite(v.value) OR NOT isfinite(v.formula) OR abs(v.value-v.formula)>1e-12*greatest(1,abs(v.formula)))))""",
        month+' repaired factor from dated inputs')


def check_reasons(con, month):
    """Verify the dated reader's reason aggregates against one independent row per gap."""
    check(con,"""WITH exact AS (SELECT trade_date,factor,reason,disposition,count(*) n,
        count_if(price_volume_valid) eligible FROM gaps GROUP BY ALL)
        SELECT coalesce(e.trade_date,d.trade_date),coalesce(e.factor,d.factor)
        FROM exact e FULL JOIN daily_gaps d USING(trade_date,factor,reason,disposition)
        WHERE e.n IS NULL OR d.n IS NULL OR (e.n,e.eligible) IS DISTINCT FROM (d.n,d.eligible)""",
        month+' daily missing reasons')
    check(con,'SELECT trade_date,factor,reason,disposition FROM daily_gaps GROUP BY ALL HAVING count(*)<>1',
          month+' duplicate daily missing reason')


def check_clocks(con, month):
    # Independently validate the main report for each new non-Size value, including
    # rows that used a previously known amount and have no new component_use entry.
    con.execute(f"""CREATE OR REPLACE TEMP TABLE recovered_finance AS SELECT p.*,f.report_period,
        f.first_disclosure,f.report_age_days FROM pairs p JOIN inputs f ON f.file_row_number=p.ord
        WHERE (p.before_mask & ~p.after_mask & ~{BITS['size']})<>0""").fetchall()
    check(con, """SELECT f.stock_code,f.trade_date,f.report_period,f.first_disclosure FROM recovered_finance f
        ASOF LEFT JOIN latest n ON n.symbol=left(f.stock_code,6) AND n.pub<f.trade_date::DATE
        WHERE n.period IS DISTINCT FROM f.report_period OR f.first_disclosure IS NULL OR
        f.first_disclosure>=f.trade_date::DATE OR f.first_disclosure<f.report_period OR
        f.report_age_days IS DISTINCT FROM f.trade_date::DATE-f.report_period OR
        NOT f.report_age_days BETWEEN 0 AND 250 OR NOT EXISTS (SELECT 1 FROM first_pub d
            WHERE d.symbol=left(f.stock_code,6) AND (d.period,d.pub)=(f.report_period,f.first_disclosure))""",
        month+' new financial value main disclosure')
    check(con, """SELECT u.ord,u.role FROM uses u LEFT JOIN delta d USING(ord)
        LEFT JOIN inputs f ON f.file_row_number=u.ord LEFT JOIN proof p
        ON (p.sid,p.part,p.term,p.template,p.pub)=(u.security_id,u.part,u.term,u.template,u.pub)
        WHERE p.sid IS NULL OR f.security_id IS NULL OR d.ord IS NULL OR
        (u.security_id,u.stock_code,u.trade_date,u.report_period,u.first_disclosure,u.template) IS DISTINCT FROM
        (f.security_id,f.stock_code,f.trade_date,f.report_period,f.first_disclosure,f.kind) OR
        (p.amt,p.route,p.witness,p.carrier,p.last_day,p.entity,p.received) IS DISTINCT FROM
        (u.amt,u.route,u.witness,u.carrier,u.last_day,u.entity,u.received) OR
        u.signal_day IS DISTINCT FROM f.trade_date::DATE OR u.pub>=u.signal_day OR u.last_day<u.signal_day
        OR u.pub<u.carrier OR u.carrier<u.part""", month+' component proof clock')
    roles = ','.join(f"('{name}','{term}',{PERIODS[offset]})" for name,(term,offset) in ROLES.items())
    check(con, f"""SELECT u.ord,u.role FROM uses u LEFT JOIN LATERAL
        (VALUES {roles}) v(role,term,part) ON v.role=u.role
        WHERE v.role IS NULL OR (v.term,v.part) IS DISTINCT FROM (u.term,u.part)
        OR month(u.report_period)=12 AND u.role IN ('parent_fy','parent4','net_fy','net4')""",
        month+' component period or TTM role')
    check(con, 'SELECT ord,role FROM uses GROUP BY ALL HAVING count(*)<>1', month+' duplicate component')
    check(con, 'SELECT ord FROM delta GROUP BY 1 HAVING count(*)<>1', month+' duplicate amount delta')
    check(con, """SELECT d.ord FROM delta d LEFT JOIN pairs p USING(ord)
        WHERE (d.stock_code,d.security_id,d.trade_date,d.signal_day) IS DISTINCT FROM
        (p.stock_code,p.security_id,p.trade_date,p.trade_date::DATE)""", month+' amount delta identity')
    check(con, """SELECT d.stock_code,d.report_period,d.first_disclosure FROM delta d WHERE d.new_clock IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM main_dates n WHERE n.symbol=left(d.stock_code,6)
            AND (n.period,n.pub,n.member)=(d.report_period,d.first_disclosure,d.new_clock))""", month+' main witness')


def overlap_rows(con):
    """Return exact overlaps for inspection. A cent-level discrepancy need not be a true restatement."""
    items = [(key, f'f.{field}', 'published_amount') for key, field in BASE_AMOUNTS.items()]
    items.extend((key, f'g.{key}', 'ttm_component') for key in ('parent0','parent4','parent_fy','net0','net4','net_fy'))
    selects = []
    for origin in ('published_amount', 'ttm_component'):
        alias = 'f' if origin == 'published_amount' else 'g'
        table = 'old_inputs' if origin == 'published_amount' else 'gap_context'
        parts = []
        for key, col, source in items:
            if source != origin:
                continue
            term, offset = ROLES[key]
            parts.append(f"('{key}','{term}',{PERIODS[offset]},{col})")
        annual_filter = (" AND (month(g.report_period)<>12 OR v.role IN ('parent0','net0'))"
                         if origin == 'ttm_component' else '')
        selects.append(f"""SELECT {alias}.security_id,{alias}.report_period,{alias}.kind,{alias}.trade_date,
            v.part,v.term,v.role,v.amt AS old_cny,p.amt AS proof_cny,p.pub,p.carrier,p.route,p.witness,'{origin}' AS origin
            FROM {table} {alias} CROSS JOIN LATERAL (VALUES {','.join(parts)}) v(role,term,part,amt)
            JOIN proof p ON (p.sid,p.part,p.term,p.template)=({alias}.security_id,v.part,v.term,{alias}.kind)
            AND p.pub<{alias}.trade_date::DATE AND (p.last_day IS NULL OR p.last_day>={alias}.trade_date::DATE)
            WHERE {alias}.first_disclosure<{alias}.trade_date::DATE AND {alias}.report_age_days BETWEEN 0 AND 250
            AND v.amt IS NOT NULL AND abs(v.amt::DECIMAL(32,2)-p.amt)>0.01 {annual_filter}""")
    return con.execute(f"""SELECT security_id,report_period,kind,part,term,role,old_cny,proof_cny,pub,carrier,
        route,witness,origin,min(trade_date),max(trade_date),count(*) FROM ({' UNION ALL '.join(selects)}) t
        GROUP BY ALL ORDER BY security_id,report_period,part,term,role,pub,witness,origin""").fetchall()


def audit(settings, pins, *, local, detail=False):
    reader = PublicationReader(settings)
    old = reader.json(pins['baseline'])
    panel = reader.json(pins['local_panel' if local else 'panel'])
    evidence = reader.json(pins['local' if local else 'evidence'])
    plan = reader.json(pins['plan'])
    if (pins['baseline'] != read(V8)['panel'] or panel['dependencies']['baseline'] != pins['baseline']
            or panel['dependencies']['evidence'] != pins['local' if local else 'evidence']
            or panel['dependencies']['plan'] != pins['plan']
            or old['months'].keys() != panel['months'].keys()):
        raise ValueError('V8/V9 source mismatch')
    total, masks, signs, conflicts = Counter(), Counter(), Counter(), Counter()
    coverage = defaultdict(Counter)
    samples = []
    with duckdb.connect(config={'threads':2,'memory_limit':'1400MB'}) as con:
        review = panel['dependencies'].get('original_value_review')
        stage = panel['dependencies'].get('pre_repair')
        if bool(stage)!=bool(review) or (not local and (review!=pins.get('old_value_review')
                or stage!=pins.get('reconstructed_panel'))):
            raise ValueError('Wrong original-value review or pre-repair panel')
        if review:
            record = reader.json(review)
            original = reader.json(stage)
            if (record['dependencies']['v8']!=pins['baseline'] or record['dependencies']['queue']!=pins['plan']
                    or record['dependencies']['filings']!=pins['filings']
                    or original['dependencies']['evidence']!=panel['dependencies']['evidence']):
                raise ValueError('Original-value review sources do not match panel')
            bind(con,reader,'independent9',record,'audit')
            bind(con,reader,'signed9',record,'confirmed')
        bind(con, reader, 'proof', evidence, 'proofs')
        bind(con, reader, 'main_dates', evidence, 'main_dates')
        con.execute("""CREATE TEMP TABLE first_pub AS SELECT symbol,period,min(pub) pub FROM main_dates GROUP BY 1,2;
            CREATE TEMP TABLE latest AS SELECT symbol,pub,max(max(period)) OVER(PARTITION BY symbol ORDER BY pub) period
            FROM first_pub GROUP BY 1,2""").fetchall()
        for month, ref in sorted(panel['months'].items()):
            current, before = reader.json(ref), reader.json(old['months'][month])
            queue_ref = plan['dependencies']['months'][month]
            if (current['dependencies']['previous'] != old['months'][month] or current['dependencies']['queue'] != queue_ref):
                raise ValueError('Month inputs differ '+month)
            bind(con, reader, 'gap_context', reader.json(queue_ref), 'context')
            for table, source, name in [('old_f',before,'model_features'),('new_f',current,'model_features'),
                    ('old_inputs',before,'financial_inputs'),('inputs',current,'financial_inputs'),
                    ('uses',current,'component_use'),('delta',current,'amount_delta'),('gaps',current,'gap_decisions'),
                    ('fallbacks',current,'ttm_fallbacks'),('prior_fallbacks',before,'ttm_fallbacks'),
                    ('daily_gaps',current,'gap_days')]:
                bind(con, reader, table, source, name)
            repaired='feature_changes' in current['outputs']
            if repaired!=bool(stage) or (repaired and current['dependencies']['stage']!=original['months'][month]):
                raise ValueError(month+' missing or conflicting repair stage')
            if repaired:
                prior = reader.json(current['dependencies']['stage'])
                for table,source,name in [('stage_f',prior,'model_features'),('stage_inputs_audit',prior,'financial_inputs'),
                        ('stage_ttm_fallbacks',prior,'ttm_fallbacks'),('changes',current,'feature_changes'),
                        ('fixes',current,'fixes'),('audited_money',current,'repair_amounts')]:
                    bind(con,reader,table,source,name)
                check_fix_sources(con,month)
                check_repair_fallbacks(con)
            rows = transitions(con, month, repaired)
            for key,metrics in check_coverage(rows,current['statistics']['coverage'],month,repaired).items():
                coverage[key].update(metrics)
            check_reasons(con,month)
            check_fallback_values(con,month)
            check_clocks(con, month)
            for pool, idx in [('all',3),('price_volume',4)]:
                month_total = 0
                for row in rows:
                    b,a,hard = row[:3]
                    n = row[idx] or 0
                    month_total += n
                    if b:
                        masks[pool,b] += n
                    for field, ok in [('denominator',True),('before',b==0),('after',a==0),
                            ('recovered',b!=0 and a==0),('exited',b==0 and a!=0),('known_blocked',hard)]:
                        if ok:
                            total[pool,field] += n
                if month_total != current['statistics']['rows' if pool=='all' else 'price_volume']:
                    raise ValueError(f'{month} {pool} denominator discrepancy')
            projection = ','.join('count_if('+col+operator+')' for col in FEATURE_NAMES.values() for operator in ('<0','=0'))
            for pool, clause in [('all',''),('price_volume',' WHERE price_volume_valid')]:
                counts = con.execute('SELECT '+projection+' FROM new_f'+clause).fetchall()[0]
                for i, key in enumerate(FEATURE_NAMES):
                    signs[pool,key,'negative'] += counts[2*i] or 0
                    signs[pool,key,'zero'] += counts[2*i+1] or 0
            bad = count(con, """SELECT count(*) FROM fallbacks b JOIN inputs f USING(file_row_number)
                WHERE f.report_period IS DISTINCT FROM b.report_period""")
            total['metadata','fallback_period_differences'] += bad
            if bad and not local:
                raise ValueError(month+' fallback view main period discrepancy')
            for row in overlap_rows(con):
                conflicts[row[12],row[10]] += row[-1]
                if detail:
                    samples.append((month,*row))
        bind(con, reader, 'planned_masks', plan, 'masks')
        expected = {(p,m):n or 0 for m,a,e in con.execute('SELECT mask,n,eligible FROM planned_masks').fetchall()
                    for p,n in [('all',a),('price_volume',e)]}
        if masks != Counter(expected):
            raise ValueError('Original missing combinations differ from V8 queue')
    result = {'months':len(old['months']), 'stage':panel['dependencies']['stage'],
              'fallback_period_differences':total['metadata','fallback_period_differences'],
              'overlaps_over_one_cent':{'/'.join(k):n for k,n in sorted(conflicts.items())}}
    for pool in ('all','price_volume'):
        rows = {field:total[pool,field] for field in ('denominator','before','after','recovered','exited','known_blocked')}
        n = rows['denominator']
        rows.update(conditional_max=n-rows['known_blocked'],
                    to_95=max(0,(95*n+99)//100-rows['after']),to_99=max(0,(99*n+99)//100-rows['after']),
                    original_missing_combinations=sum(1 for (p,m),v in masks.items() if p==pool and v),
                    signed={k:{name:signs[pool,k,name] for name in ('negative','zero')} for k in FEATURE_NAMES})
        rows['coverage'] = {group:dict(coverage[pool,group]) for group in GROUPS}
        result[pool] = rows
    if detail:
        result['conflict_columns'] = ['month','security_id','report_period','kind','part','term','role','old_cny',
            'proof_cny','pub','carrier','route','witness','origin','first_signal','last_signal','rows']
        result['conflict_rows'] = samples
    return result


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--local', action='store_true', help='Read the immutable local-stage checkpoint')
    parser.add_argument('--conflicts', action='store_true', help='Print issuer, period, role, amounts and original witness for each discrepancy')
    parser.add_argument('--future-review', action='store_true', help='Review V8 nonmissing amounts against dated original and later supplier versions')
    parser.add_argument('--out-dir',type=Path, help='New output directory for the future-version review')
    args = parser.parse_args()
    if args.out_dir and not args.future_review:
        parser.error('--out-dir requires --future-review')
    if args.future_review:
        with duckdb.connect(config={'threads':2,'memory_limit':'1600MB'}) as connection:
            pins = read(RELEASE)
            reader = PublicationReader(load_settings())
            docs = verified_future_rows(connection,reader,pins)
            counts = connection.execute("""SELECT decision,count(*) AS field_days,count(DISTINCT(security_id,trade_date)) AS days,
                count(DISTINCT security_id) AS issuers FROM future_review GROUP BY 1 ORDER BY 1""").fetchall()
            summary = dict(baseline=pins['baseline'],panda=reader.json(pins['local'])['dependencies']['financial'],
                           directory=pins['directory'],counts=counts,examined=sum(x['document'] is not None for x in docs))
            if args.out_dir:
                from .lake import sha256
                args.out_dir.mkdir(parents=True,exist_ok=False)
                path = args.out_dir/'review.parquet'
                connection.sql('FROM future_review ORDER BY security_id,trade_date,report_period,part,role').write_parquet(str(path))
                refs = args.out_dir/'documents.json'
                refs.write_text(json.dumps(docs,ensure_ascii=False,indent=2),encoding='utf-8')
                summary.update(review_sha256=sha256(path),documents_sha256=sha256(refs),code_sha256=sha256(Path(__file__)))
                (args.out_dir/'manifest.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(summary,default=str,indent=2))
    else:
        print(json.dumps(audit(load_settings(), read(RELEASE), local=args.local, detail=args.conflicts), default=str, indent=2))
