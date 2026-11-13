"""Two reviewed pre-transition reports with Yuan table headers and a separate CNY/CAS accounting note."""
from decimal import Decimal
import re

from .financial_disclosure import compact
from .financial_filing_campaign import date_evidence
from .financial_repair_pages import issuer_proof
from .identity_alias import ALIAS, EFFECTIVE, OLD, OFFICIAL_SHA, SECURITY_ID
from .ml_complete_issuer_alias import verify_candidate_identity
from .ml_complete_queue import bind_ref, read
from .ml_disclosure_evidence import public_rows
from .style_coverage_sources import TERMS


ANNUAL = '607a4bf78a995d28361cc3782c734061f818ca0c49af9a70697b0849ea2db22d'
QUARTER = '997017a36dce73d728200f5945f6335ca472412546db2b36e3e194e2452bea18'
REPORTS = {
    '2019-12-31': (ANNUAL, '2020-04-01', {'profit':(68,69),'parent_profit':(68,69)}),
    '2020-03-31': (QUARTER, '2020-04-10', {'assets':(10,11),'parent_equity':(10,13),'revenue':(15,15),
                                           'profit':(15,17),'parent_profit':(15,17)}),
}
LABELS = {'profit':r'五、净利润\(净亏损以.*号填列\)', 'parent_profit':r'1[.]归属于母公司所有者的净利润',
          'parent_equity':'归属于母公司所有者权益合计', 'assets':'资产总计', 'revenue':'其中:营业收入'}
NUMBER = re.compile(r'(?<![0-9.,])-?[0-9][0-9,]*[.][0-9]{2}(?![0-9.,])')


def read_current(pages, term, head, page, header):
    balance = term in ('assets','parent_equity')
    title = '1、合并资产负债表' if balance else '3、合并利润表'
    lines = [compact(t) for t in pages[head]]
    if not all(lines.count(label)==1 for label in (title,'单位:元',header)):
        return None
    if not lines.index(title)<lines.index('单位:元')<lines.index(header):
        return None
    found = []
    for n in range(head,page+1):
        for raw in pages[n][lines.index(header)+1 if n==head else 0:]:
            text = compact(raw)
            if re.fullmatch(r'[0-9]+[、.]?(?:合并|母公司)(?:利润表|资产负债表|现金流量表)',text):
                return found[0] if len(found)==1 else None
            nums = list(NUMBER.finditer(raw))
            if n==page and len(nums)==2 and re.fullmatch(LABELS[term],compact(raw[:nums[0].start()])):
                found.append(Decimal(nums[0][0].replace(',','')))
    return found[0] if len(found)==1 else None


def add_reviewed_alias_originals(con, reader, pins):
    """After proposals(), bind seven reviewed current lines and verified subsequent identical supplier observations."""
    import fitz
    filing = reader.json(pins['filings'])
    if filing['dependencies']['campaign']!=pins['filing_campaign']:
        raise ValueError('Wrong completed filing review for the alias')
    targets = reader.json(filing['outputs']['identity_targets'])
    if targets['directory']!=pins['directory'] or targets['baseline']!=pins['baseline']:
        raise ValueError('Alias report targets do not match the frozen queue')
    if 'issuer_days' not in {x[0] for x in con.execute('SHOW TABLES').fetchall()}:
        verify_candidate_identity(con,reader,pins)
    bind_ref(con,reader,'alias_origin_traces',filing['outputs']['traces'])
    records = []
    annual_basis_verified = False
    for target in sorted(targets['targets'],key=lambda t:t['pub']):
        period = target['part']
        if target['security_id']!=OLD or period not in REPORTS:
            continue
        sha,pub,slots = REPORTS[period]
        doc, = target['documents']
        did = target['doc_id']
        if (target['pub']!=pub or doc['announced_on']!=pub or not date_evidence(doc) or doc['symbol']!=OLD
                or doc['kind']!='report' or pub>=EFFECTIVE):
            raise ValueError('Unexpected dated source for the alias')
        traces = con.execute('SELECT sha,url FROM alias_origin_traces WHERE (id,sid,pub)=(?,?,?::DATE)',
                             [did,OLD,pub]).fetchall()
        if traces!=[(sha,doc['url'])]:
            raise ValueError('Reviewed source differs from the completed filing receipt')
        side = read(reader.settings.raw/'official_filings/ml_complete_v9/pdf_by_url'/did[:2]/(did+'.json'))
        if side['url']!=doc['url'] or side['document']['sha256']!=sha:
            raise ValueError('Alias PDF source cache mismatch')
        with fitz.open(reader.file(side['document'])) as pdf:
            if not issuer_proof(pdf,doc,True):
                raise ValueError('Alias PDF issuer does not match the historical code')
            if sha==ANNUAL:
                note = compact(pdf[87].get_text(sort=True))+compact(pdf[88].get_text(sort=True))
                annual_basis_verified = ('本集团编制的财务报表符合企业会计准则的要求' in note
                                         and '本集团编制本财务报表时所采用的货币为人民币' in note)
            else:
                policy = compact(pdf[24].get_text(sort=True))
                if not ('企业会计准则第14号' in policy and '公司2020年1月1日将原计入' in policy):
                    raise ValueError('Quarterly accounting basis changed')
            if not annual_basis_verified:
                raise ValueError('Separate CNY/CAS note is missing')
            pages = {n:pdf[n-1].get_text(sort=True).splitlines() for h,e in slots.values() for n in range(h,e+1)}
            for field in target['fields']:
                term = field['term']
                if term not in slots:
                    continue
                head,page = slots[term]
                instant = term in ('assets','parent_equity')
                header = ('项目2019年度2018年度' if sha==ANNUAL else
                          '项目2020年3月31日2019年12月31日' if instant else '项目本期发生额上期发生额')
                value = read_current(pages,term,head,page,header)
                if value is None:
                    raise ValueError('Targeted printed column is missing or ambiguous: '+term)
                witness = '|'.join((f'{sha}@{page}','元','consolidated','instant' if instant else 'ytd',
                                    f'header={head}',OLD,doc['url'],ANNUAL+'@88-89',OFFICIAL_SHA))
                records.append(dict(part=period,term=term,first_pub=pub,amt=value,lo=field['lo'],hi=field['hi'],witness=witness))
    public_rows(con,records,'alias_reviewed_lines',dict(part='DATE',term='VARCHAR',first_pub='DATE',amt='DECIMAL(32,2)',
                lo='DATE',hi='DATE',witness='VARCHAR'))
    # Both physical codes carry the same supplier package. Any intervening conflicting amount or edition
    # ends this original-document route. A later identical read does not resurrect a superseded original.
    branches = []
    for term in sorted({k for _,_,slots in REPORTS.values() for k in slots}):
        panda,table,code = TERMS[term]
        src = 'bal' if table=='FS_Combas' else 'ins'
        branches.append(f"""SELECT a.*,p.pub,min(p.{panda}::DECIMAL(32,2)) observed,
            bool_and(p.{panda}::DECIMAL(32,2)=a.amt AND p.balance_check='pass' AND p.same_day_contents=1
                AND p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier')
                AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND p.if_adjusted IN (0,1)) IS TRUE
                AND count(p.{panda})=2 AND count(*)=2 AND count(DISTINCT p.stock_code)=2
                AND min(p.if_adjusted)=max(p.if_adjusted)
                AND (p.pub<>a.first_pub OR min(p.if_adjusted)=0 AND max(p.if_adjusted)=0) AS verified,
            string_agg(p.version_id,'|' ORDER BY p.stock_code) editions,max(p.retrieved_at)::VARCHAR received,
            min(n.src_member||'@'||n.src_start::VARCHAR) native,
            min(n2.src_member||'@'||n2.src_start::VARCHAR) alias_native FROM alias_reviewed_lines a
            JOIN ps p ON p.security_id='{SECURITY_ID}' AND p.stock_code IN ('{OLD}','{ALIAS}') AND p.part=a.part
            JOIN {src} n ON n.Stkcd='{OLD[:6]}' AND n.Accper::DATE=a.part AND n.Typrep='A' AND n.IfCorrect='0'
                AND nullif(n.DeclareDate,'') IS NULL AND n.{code}::DECIMAL(32,2)=a.amt
            JOIN {src} n2 ON n2.Stkcd='{ALIAS[:6]}' AND n2.Accper::DATE=a.part AND n2.Typrep='A' AND n2.IfCorrect='0'
                AND nullif(n2.DeclareDate,'') IS NULL AND n2.{code}::DECIMAL(32,2)=a.amt
            WHERE a.term='{term}' AND (p.pub IS NULL OR p.pub>=a.first_pub)
            GROUP BY a.part,a.term,a.first_pub,a.amt,a.lo,a.hi,a.witness,p.pub""")
    con.execute('CREATE TEMP TABLE alias_checked_versions AS '+' UNION ALL '.join(branches)).fetchall()
    same_balance = ' AND '.join(f'count({field})=2 AND min({field})=max({field})'
                                for field in ('total_assets','total_liabilities','pretax_profit','revenue'))
    con.execute(f"""CREATE TEMP TABLE alias_matching_observations AS WITH same_package AS (
        SELECT part,pub FROM ps WHERE security_id='{SECURITY_ID}' GROUP BY part,pub
        HAVING count(*)=2 AND count(DISTINCT stock_code)=2 AND bool_and(stock_code IN ('{OLD}','{ALIAS}'))
          AND count(DISTINCT version_id)=2 AND min(if_adjusted)=1 AND max(if_adjusted)=1 AND {same_balance})
        SELECT DISTINCT p.security_id AS sid,v.part,v.term,v.pub,v.amt,p.version_id FROM alias_checked_versions v
        JOIN same_package pair ON (pair.part,pair.pub)=(v.part,v.pub)
        JOIN ps p ON p.security_id='{SECURITY_ID}' AND (p.part,p.pub)=(v.part,v.pub)
        WHERE v.verified AND v.pub>v.first_pub AND v.pub<v.hi""").fetchall()
    # Reconfirm a comparative observed on a *different* published main report only if the distinct
    # carrier date/period is independently known; do not re-date the original or guess its carrier.
    con.execute(f"""CREATE TEMP TABLE alias_origin_candidates AS WITH tagged AS (
        SELECT a.*,CASE WHEN pub=first_pub THEN part ELSE (
            SELECT min(d.period) FROM main_dates d WHERE d.symbol='{OLD[:6]}' AND d.pub=a.pub AND d.period>a.part
            HAVING count(DISTINCT d.period)=1) END AS carrier FROM alias_checked_versions a
        WHERE a.verified AND a.pub<a.hi AND EXISTS(SELECT 1 FROM alias_checked_versions f
            WHERE (f.part,f.term,f.pub)=(a.part,a.term,a.first_pub) AND f.verified)
        AND NOT EXISTS(SELECT 1 FROM alias_checked_versions v WHERE (v.part,v.term)=(a.part,a.term)
            AND (v.pub IS NULL OR v.pub<=a.pub AND NOT v.verified))
        AND NOT EXISTS(SELECT 1 FROM new_revisions rev WHERE rev.sid IN ('{OLD}','{ALIAS}')
            AND rev.part=a.part AND rev.pub BETWEEN a.first_pub AND a.pub)
        AND NOT EXISTS(SELECT 1 FROM notices n WHERE n.Symbol IN ('{OLD[:6]}','{ALIAS[:6]}')
            AND n.yr=year(a.part) AND n.pub BETWEEN a.first_pub AND a.pub))
        SELECT DISTINCT '{SECURITY_ID}' sid,part,term,pub,amt,carrier,'general_only' AS template,NULL::VARCHAR entity,
            'printed_alias_original_currency' route,concat_ws('|',witness,'original_pub='||first_pub::VARCHAR,
                'panda='||editions,'CSMAR='||native,'aliasCSMAR='||alias_native) witness,received,
            least(hi,(SELECT min(v.pub) FROM alias_checked_versions v WHERE (v.part,v.term)=(t.part,t.term)
                AND NOT v.verified AND v.pub>t.pub),
                (SELECT min(n.pub) FROM notices n WHERE n.Symbol IN ('{OLD[:6]}','{ALIAS[:6]}') AND n.yr IN(year(t.part),year(t.carrier)) AND n.pub>t.pub),
                (SELECT min(n.pub) FROM new_revisions n WHERE n.sid IN ('{OLD}','{ALIAS}') AND n.part IN(t.part,t.carrier) AND n.pub>t.pub)) AS cutoff
        FROM tagged t WHERE carrier IS NOT NULL AND EXISTS(SELECT 1 FROM issuer_days WHERE day BETWEEN t.lo AND t.hi AND day>t.pub)""").fetchall()
    con.execute('INSERT INTO candidates BY NAME SELECT * FROM alias_origin_candidates').fetchall()
    con.execute(f"""CREATE OR REPLACE TEMP TABLE target AS SELECT sid,part,term,min(lo) lo,max(hi) hi FROM (
        FROM target UNION ALL SELECT '{SECURITY_ID}',part,term,lo,hi FROM alias_reviewed_lines) GROUP BY 1,2,3""").fetchall()
