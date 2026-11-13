"""Verify separately printed ordinary revenue on an otherwise financial-sector annual statement."""
from decimal import Decimal
import re

from .financial_repair_pages import issuer_proof
from .ml_complete_independent import original_documents
from .ml_disclosure_evidence import public_rows
from .ml_finance_history import SECTORS
from .ml_finance_plan import PINS as V4
from .ml_complete_queue import read
from .style_coverage_sources import bind


ROUTE = 'printed_sector_ordinary_revenue'
AMOUNT = r'(-?[0-9][0-9,]*[.][0-9]{2})'


def statement_pair(lines, year):
    """Read only the two CNY columns under a consolidated statement heading and its ordinary-revenue caption."""
    headings = [i for i,line in enumerate(lines) if re.fullmatch(r'\s*合并利润表\s*',line)]
    if len(headings)!=1:
        return None
    rows = lines[headings[0]+1:]
    headers = [i for i,line in enumerate(rows) if re.fullmatch(r'\s*项目\s+附注\s+本期金额\s+上期金额\s*',line)]
    if len(headers)!=1:
        return None
    header = headers[0]
    title = ''.join(''.join(rows[:header]).split())
    if str(year)+'年度' not in title or '金额单位均为人民币元' not in title:
        return None
    values = {}
    for line in rows[header+1:]:
        if '母公司利润表' in line or '合并现金流量表' in line:
            break
        for caption,label in [('一、营业总收入','total'),('其中：营业收入','ordinary')]:
            match = re.fullmatch(r'\s*'+caption+r'\s+(?:[六七]、注释\s*\d+\s+)?'+AMOUNT+r'\s+'+AMOUNT+r'\s*',line)
            if not match:
                continue
            if label in values or (label=='ordinary' and 'total' not in values):
                return None
            values[label] = tuple(Decimal(n.replace(',','')) for n in match.groups())
    return values if values.keys()=={'total','ordinary'} else None


def _printed(reader, documents, key):
    import fitz
    verified = {}
    for item in documents.get(key,{}).values():
        ref = item.get('document')
        if item.get('kind')!='report' or not ref:
            continue
        with fitz.open(reader.file(ref)) as pdf:
            if not issuer_proof(pdf,item,True):
                continue
            for page in pdf:
                text = page.get_text(sort=True)
                if '其中：营业收入' not in text:
                    continue
                pair = statement_pair(text.splitlines(),int(key[1][:4]))
                if pair:
                    witness = f"{ref['sha256']}@{page.number+1}|元|consolidated|ytd|{item['url']}"
                    verified.setdefault((pair['ordinary'],pair['total']),set()).add(witness)
    if len(verified)==1:
        (amounts,witnesses), = verified.items()
        return *amounts,';'.join(sorted(witnesses))
    return None


def repeat_revenue_boundaries(con):
    """Identify only the adjacent-day duplicate of the identical, continuously valid paired FS fact."""
    con.execute("""CREATE OR REPLACE TEMP TABLE repeat_revenue_facts AS WITH verified AS (
        SELECT p.sid,x.part,p.pub,x.amt FROM financial_revenue_pairs p CROSS JOIN LATERAL
        (VALUES (p.part,p.current_amt),(p.prior_part,p.prior_amt)) x(part,amt)),
        linked AS (SELECT f.* FROM facts f JOIN verified v ON (f.security_id,f.part,f.pub,f.amount)=
            (v.sid,v.part,v.pub,v.amt) WHERE f.term='revenue' AND f.route='csmar_clean_statement'
            AND nullif(f.member,'') IS NOT NULL AND nullif(f.locator,'') IS NOT NULL AND nullif(f.witness,'') IS NOT NULL)
        SELECT DISTINCT n.* FROM linked n JOIN linked old ON old.starts+1=n.starts
            AND (old.security_id,old.part,old.term,old.pub,old.amount,old.route,old.member,old.locator,old.witness)=
                (n.security_id,n.part,n.term,n.pub,n.amount,n.route,n.member,n.locator,n.witness)
        WHERE NOT EXISTS (SELECT 1 FROM facts other WHERE (other.security_id,other.part,other.term)=
            (n.security_id,n.part,n.term) AND other.starts IN (n.starts,old.starts)
            AND (other.pub,other.amount,other.route,other.member,other.locator,other.witness) IS DISTINCT FROM
                (n.pub,n.amount,n.route,n.member,n.locator,n.witness))""").fetchall()


def register_financial_revenue(con, reader, pins):
    """After proposals(), create financial_revenue_pairs and add both dated ingredients to candidates."""
    panel = reader.json(pins['local_panel'])
    if panel['dependencies']['baseline']!=pins['baseline'] or panel['dependencies']['evidence']!=pins['local']:
        raise ValueError('Mismatched local revenue review inputs')
    catalog = reader.json(reader.json(read(V4)['history'])['dependencies']['catalog'])
    desc = {d['id']:d for d in reader.json(catalog['outputs']['fields'])}
    field = desc['csmar.FS_Comins.B001101000']
    if field['name']!='营业收入' or field['unit']!='元' or desc['csmar.FS_Comins.B001100000']['name']!='营业总收入':
        raise ValueError('Ordinary revenue definition changed')
    parts = [reader.json(m)['outputs'] for m in panel['months'].values()]
    for name,key in [('income_review_gaps','gap_decisions'),('income_review_inputs','financial_inputs')]:
        bind(con,name,[reader.file(m[key]) for m in parts])
    con.execute("""CREATE TEMP TABLE income_review_periods AS SELECT f.security_id sid,f.report_period AS main,
        last_day(f.report_period-INTERVAL '1 year') AS prior,f.kind,f.first_disclosure pub,min(f.trade_date::DATE) lo,
        max(f.trade_date::DATE) hi,count(*) n,count_if(f.price_volume_valid) AS eligible,
        min(f.revenue_ytd_cny)::DECIMAL(32,2) min_current,max(f.revenue_ytd_cny)::DECIMAL(32,2) max_current,
        min(f.prior_revenue_ytd_cny)::DECIMAL(32,2) min_prior,max(f.prior_revenue_ytd_cny)::DECIMAL(32,2) max_prior
        FROM income_review_inputs f JOIN income_review_gaps g USING(security_id,stock_code,trade_date)
        WHERE g.reason='financial_template_income' AND f.security_id=f.stock_code AND f.kind IN ('broker','bank','insurance','diversified')
        AND month(f.report_period)=12 AND f.first_disclosure<f.trade_date::DATE AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250
        GROUP BY 1,2,3,4,5""").fetchall()
    con.execute("""CREATE TEMP TABLE income_review_candidates AS SELECT t.*,d.pub AS prior_pub,
        a.B001101000::DECIMAL(32,2) AS cur,b.B001101000::DECIMAL(32,2) AS pre,
        a.B001100000::DECIMAL(32,2) AS total,b.B001100000::DECIMAL(32,2) AS prior_total,
        concat_ws('|',a.src_member||'@'||a.src_start::VARCHAR,b.src_member||'@'||b.src_start::VARCHAR) AS fs_witness
        FROM income_review_periods t JOIN ins a ON a.Stkcd=left(t.sid,6) AND a.Accper::DATE=t.main
        JOIN ins b ON b.Stkcd=a.Stkcd AND b.Accper::DATE=t.prior
        JOIN (SELECT symbol,period,min(pub) pub FROM main_dates GROUP BY 1,2) d ON d.symbol=a.Stkcd AND d.period=t.prior
        WHERE a.B001101000 IS NOT NULL AND b.B001101000 IS NOT NULL AND b.B001101000::DECIMAL(32,2)<>0
          AND d.pub<t.pub AND EXISTS(SELECT 1 FROM main_dates n WHERE n.symbol=d.symbol AND n.period=t.main AND n.pub=t.pub)
          AND (t.min_current IS NULL OR t.min_current=t.max_current AND t.min_current=a.B001101000::DECIMAL(32,2))
          AND (t.min_prior IS NULL OR t.min_prior=t.max_prior AND t.min_prior=b.B001101000::DECIMAL(32,2))""").fetchall()
    cols = ('sid','main','prior','kind','pub','lo','hi','n','eligible','prior_pub','cur','pre','total','prior_total','fs_witness')
    candidates = [dict(zip(cols,row)) for row in con.execute('SELECT '+','.join(cols)+' FROM income_review_candidates').fetchall()]
    keys = {(v['sid'],str(v[period]),str(v[day])) for v in candidates for period,day in [('main','pub'),('prior','prior_pub')]}
    documents = original_documents(reader,pins,keys) if keys else {}
    pages = {key:_printed(reader,documents,key) for key in keys}
    results = []
    for v in candidates:
        key = (v['sid'],str(v['main']),str(v['pub']))
        earlier_key = (v['sid'],str(v['prior']),str(v['prior_pub']))
        now,previous = pages[key],pages[earlier_key]
        if not now or not previous or now[0]!=(v['cur'],v['pre']) or now[1]!=(v['total'],v['prior_total']):
            continue
        if (previous[0][0],previous[1][0])!=(v['pre'],v['prior_total']):
            continue
        # Same pub must reproduce both ordinary and total separately. Require the old-period edition
        # on the current announcement day as well as its own independently documented first edition.
        versions = []
        for part,day,ordinary,total in [(v['main'],v['pub'],v['cur'],v['total']),(v['prior'],v['pub'],v['pre'],v['prior_total']),
                                       (v['prior'],v['prior_pub'],v['pre'],v['prior_total'])]:
            rows = con.execute("""SELECT version_id,retrieved_at FROM clean WHERE security_id=? AND part=? AND pub=?
                      AND revenue::DECIMAL(32,2)=? AND total_revenue::DECIMAL(32,2)=?""",
                      [v['sid'],part,day,ordinary,total]).fetchall()
            if len(rows)!=1:
                break
            versions.append(rows[0])
        if len(versions)!=3:
            continue
        sector = SECTORS[v['kind']]+'ins'
        ident = con.execute(f"""SELECT min(InstitutionID) FROM {sector} WHERE Stkcd=? AND Typrep='A' AND
            (EndDate::DATE=? AND B001100000::DECIMAL(32,2)=? OR EndDate::DATE=? AND B001100000::DECIMAL(32,2)=?)
            HAVING count(*)=2 AND count(DISTINCT EndDate)=2 AND count(DISTINCT InstitutionID)=1
               AND count(nullif(InstitutionID,''))=2""",[v['sid'][:6],v['main'],v['total'],v['prior'],v['prior_total']]).fetchall()
        if not ident:
            continue
        witness = '|'.join((now[2],previous[2],v['fs_witness'],*(version for version,_ in versions)))
        results.append(dict(sid=v['sid'],part=v['main'],prior_part=v['prior'],template=v['kind'],entity=ident[0][0],
                            pub=v['pub'],cutoff=v['hi'],current_amt=v['cur'],prior_amt=v['pre'],
                            current_witness=witness+'|role=income',prior_witness=witness+'|role=income_py',
                            prior_pub=v['prior_pub'],lo=v['lo'],route=ROUTE,received=max(str(t) for _,t in versions)))
    public_rows(con,results,'financial_revenue_pairs',dict(sid='VARCHAR',part='DATE',prior_part='DATE',template='VARCHAR',
                entity='VARCHAR',pub='DATE',cutoff='DATE',current_amt='DECIMAL(32,2)',prior_amt='DECIMAL(32,2)',
                current_witness='VARCHAR',prior_witness='VARCHAR',prior_pub='DATE',lo='DATE',route='VARCHAR',received='VARCHAR'))
    con.execute("""CREATE OR REPLACE TEMP TABLE target AS SELECT sid,part,term,min(lo) lo,max(hi) hi FROM (
        SELECT * FROM target UNION ALL SELECT p.sid,v.part,'revenue',p.lo,p.cutoff
        FROM financial_revenue_pairs p CROSS JOIN LATERAL (VALUES (p.part),(p.prior_part)) v(part)) GROUP BY 1,2,3""").fetchall()
    con.execute("""INSERT INTO candidates SELECT DISTINCT p.sid,x.part,'revenue',p.pub,x.amt,p.part,p.template,
        p.entity,p.route,x.witness,p.received,p.cutoff FROM financial_revenue_pairs p CROSS JOIN LATERAL
        (VALUES (p.part,p.current_amt,p.current_witness),(p.prior_part,p.prior_amt,p.prior_witness)) x(part,amt,witness)""").fetchall()
