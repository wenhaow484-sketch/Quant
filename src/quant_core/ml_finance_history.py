"""本地 CSMAR 正式报表、公布日与科目更正链。金额账本按证券、期间、科目去重。"""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re
import unicodedata

import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_indicator_library import IndicatorLibrary
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import NS,POLICY,V3
from .replay_inputs import FrozenReader
from .style_coverage_sources import TERMS,bind
from .style_panel import save

SECTORS={'bank':'FS_BCom','broker':'FS_SCom','insurance':'FS_ICom','diversified':'FS_Dcom'}
AMOUNTS={t:(table,code) for t,(_,table,code) in TERMS.items()}
OBJECT={'FS_Combas':'1','FS_Comins':'2','FS_Comscfd':'3'}
EVIDENCE_COLS=['security_id','part','term','pub','amount','route','member','locator','witness']
LABELS={'profit':{'净利润'},'parent_profit':{'归属于母公司所有者的净利润','归属于母公司股东的净利润'},
        'revenue':{'营业收入'},'ocf':{'经营活动产生的现金流量净额'},
        'assets':{'资产总计','资产合计'},'liabilities':{'负债合计','负债总计'},
        'parent_equity':{'归属于母公司所有者权益合计','归属于母公司股东权益合计','归属于母公司所有者权益(或股东权益)合计'}}


def label_matches(term: str,label: str) -> bool:
    name=''.join(unicodedata.normalize('NFKC',label).split())
    name=re.sub(r'^(?:[一二三四五六七八九十\d]+[.、]|其中:)+','',name)
    name=re.sub(r'\((?:净亏损|亏损总额|亏损)以[“"「]?[-—−][”"」]?号填列\)$','',name)
    return name in LABELS[term]


def chain(first,final,declared,events):
    """同日完全相同的更正可归并。有分歧或断链时仅单独核验终值。"""
    if first is None or final is None or not events or any(e[0] is None for e in events):
        return []
    by_day=defaultdict(set)
    for day,before,after,ok in events:
        if not ok or before is None or after is None:
            return []
        by_day[day].add((Decimal(str(before)),Decimal(str(after))))
    days=sorted(by_day)
    if days[0]<=first or not set(declared)<=set(days) or any(len(v)!=1 for v in by_day.values()):
        return []
    pairs=[next(iter(by_day[d])) for d in days]
    if any(p[1]!=q[0] for p,q in zip(pairs,pairs[1:])) or pairs[-1][1]!=Decimal(str(final)):
        return []
    return [(first,pairs[0][0])]+[(d,pair[1]) for d,pair in zip(days,pairs)]


def bind_dates(con):
    con.execute("""CREATE TEMP TABLE dates AS WITH printed AS (
        SELECT Stkcd symbol,Accper::DATE period,try_cast(Annodt AS DATE) pub,Reptyp=quarter(Accper::DATE)::VARCHAR matched,
            src_member member,src_start AS pos FROM IAR_Rept WHERE Sctcd=CASE WHEN starts_with(Stkcd,'6') THEN '1' ELSE '2' END
        UNION ALL SELECT Stkcd,Accper::DATE,try_cast(Actudt AS DATE),true,src_member,src_start FROM IAR_Forecdt
            WHERE Sctcd=CASE WHEN starts_with(Stkcd,'6') THEN '1' ELSE '2' END)
        SELECT symbol,period,min(pub) pub,min(member) member,count(distinct pub) date_count
        FROM printed GROUP BY ALL HAVING count(distinct pub)=1 AND bool_and(matched) AND min(pub)>=period""")
    con.execute("""CREATE TEMP TABLE regular AS SELECT DISTINCT Stkcd symbol,Accper::DATE period FROM FI_T1
        WHERE Source='0' AND Typrep='A'""")


def statements(lib,con):
    con.create_function('ml_label_matches',label_matches)
    pieces=[]
    for term,(table,field) in AMOUNTS.items():
        info=lib.catalog['csmar.'+table+'.'+field]
        if not lib.trusted[table] or info['unit']!='元' or len(info['source_definitions'])!=1:
            raise ValueError('unreviewed financial amount '+field)
        pieces.append(f"""SELECT n.security_id,n.stock_code,n.part,n.term,'{field}' code,'{OBJECT[table]}' object_code,
            cast(a.{field} AS DECIMAL(30,2)) AS amount,a.IfCorrect flag,a.DeclareDate declared,
            a.src_member member,a.src_start pos,d.pub,d.member date_member,r.symbol IS NOT NULL periodic
            FROM requested n JOIN {table} a ON n.term='{term}' AND left(n.stock_code,6)=a.Stkcd
              AND n.part=a.Accper::DATE AND a.Typrep='A'
            LEFT JOIN dates d ON d.symbol=a.Stkcd AND d.period=n.part LEFT JOIN regular r ON r.symbol=a.Stkcd AND r.period=n.part
            QUALIFY count(*) OVER(PARTITION BY n.security_id,n.part,n.term)=1""")
    con.execute('CREATE TEMP TABLE fs AS '+' UNION ALL '.join(pieces))
    con.execute("""CREATE TEMP TABLE corrections AS SELECT f.security_id,f.part,f.term,e.event_day::DATE AS event_day,
        try_cast(e.before_yuan AS DECIMAL(30,2)) AS before_amt,try_cast(e.after_yuan AS DECIMAL(30,2)) AS after_amt,
        coalesce(e.state_role='A' AND e.ReportObject=f.object_code AND e.AccountingSubjectCode=f.code
        AND ml_label_matches(f.term,e.AccountingSubject)
        AND e.CorrectionDescription='1' AND e.SubjectType IN ('1','2') AND e.link_status IN ('matched_id','matched_composite')
        AND e.amount_status IN ('exact','within_display_precision','adjustment_missing')
        AND (e.original_notice_day IS NULL OR e.original_notice_day::DATE=f.pub),false) AS ok,e.src_member,e.src_start
        FROM fs f JOIN event_rows e ON e.security_id=f.security_id AND e.stated_period::DATE=f.part
        AND (e.AccountingSubjectCode=f.code OR (nullif(e.AccountingSubjectCode,'') IS NULL AND
             (e.ReportObject=f.object_code OR e.ReportObject IS NULL)))
        WHERE e.state_role='A' OR e.state_role IS NULL""")
    con.execute("""CREATE TEMP TABLE listed AS SELECT DISTINCT f.security_id,f.part,f.term,try_cast(trim(d) AS DATE) AS pub
        FROM fs f,unnest(string_split(f.declared,',')) dates(d) WHERE nullif(trim(d),'') IS NOT NULL""")
    con.execute("""CREATE TEMP TABLE notices AS SELECT DISTINCT a.Symbol symbol,try_cast(trim(y) AS INTEGER) yr,
        try_cast(a.DeclareDate AS DATE) pub FROM AEC_FinResAnn a,unnest(string_split(a.Accper,',')) years(y)
        WHERE nullif(a.AnnouncementID,'') IS NOT NULL""")
    con.execute("""CREATE TEMP TABLE related AS SELECT security_id,part,term,count(*) n,max(event_day) AS latest,
        count_if(event_day IS NULL)>0 AS undated FROM corrections GROUP BY ALL""")
    con.execute("""CREATE TEMP TABLE dated AS SELECT f.*,coalesce(h.n,0) correction_rows,h.latest,coalesce(h.undated,false) undated,
        z.last_declared,z.malformed FROM fs f LEFT JOIN related h USING(security_id,part,term)
        LEFT JOIN (SELECT security_id,part,term,max(pub) last_declared,bool_or(pub IS NULL) malformed FROM listed GROUP BY ALL) z
        USING(security_id,part,term)""")
    con.execute("""CREATE TEMP TABLE evidence AS SELECT security_id,part,term,pub,amount,'csmar_clean_statement' route,
        member,pos locator,date_member witness FROM dated WHERE periodic AND pub IS NOT NULL AND amount IS NOT NULL AND
        flag='0' AND coalesce(declared,'')='' AND correction_rows=0""")
    # 后一次修订的期末/YTD终值，只能在最后已披露的更正之后使用。此前值另外走闭合链。
    con.execute("""INSERT INTO evidence SELECT f.security_id,f.part,f.term,f.last_declared,f.amount,'csmar_published_terminal',
        f.member,f.pos,f.date_member FROM dated f JOIN notices n ON n.symbol=left(f.stock_code,6)
        AND n.yr=year(f.part) AND n.pub=f.last_declared
        WHERE f.periodic AND f.pub IS NOT NULL AND f.amount IS NOT NULL AND f.flag='1' AND NOT f.malformed
        AND NOT f.undated AND f.last_declared>f.pub AND (f.latest IS NULL OR f.latest<=f.last_declared)
        AND NOT EXISTS (SELECT 1 FROM corrections e WHERE e.security_id=f.security_id AND e.part=f.part AND e.term=f.term
             AND e.event_day=f.last_declared AND (NOT e.ok OR e.after_amt IS DISTINCT FROM f.amount))""")
    sql="""SELECT f.security_id,f.part,f.term,f.pub,f.amount,f.member,f.pos,f.declared,c.event_day,c.before_amt,c.after_amt,
        c.ok,c.src_member,c.src_start FROM dated f JOIN corrections c USING(security_id,part,term)
        WHERE f.periodic AND f.amount IS NOT NULL AND f.pub IS NOT NULL AND NOT coalesce(f.malformed,false)
        ORDER BY f.security_id,f.part,f.term,c.event_day,c.src_start"""
    rows=con.execute(sql).fetchall()
    from itertools import groupby
    from datetime import date
    additions=[]
    for key,items in groupby(rows,key=lambda x:x[:3]):
        group=list(items)
        first,final,member,pos,declared=group[0][3:8]
        stamps={date.fromisoformat(d.strip()) for d in (declared or '').split(',') if d.strip()}
        witness='|'.join(sorted({str(x[-2])+'@'+str(x[-1]) for x in group}))
        for pub,value in chain(first,final,stamps,[x[8:12] for x in group]):
            additions.append((*key,pub,value,'csmar_closed_correction_chain',member,pos,witness))
    if additions:
        con.register('chain_entries',pd.DataFrame(additions,columns=EVIDENCE_COLS))
        con.execute('INSERT INTO evidence SELECT * FROM chain_entries')


def comparative_equity(lib,con):
    """所有者权益变动表 C 为同份年报上年合并列。只取具名期末或利润行，并与元底稿核对。"""
    if not lib.trusted['FN_FN046']:
        raise ValueError('unverified equity movements')
    f=lib.catalog['csmar.FN_FN046.Typrep']
    if 'C＝合并上期' not in next(iter(f['source_definitions'].values()))['definition']:
        raise ValueError('changed comparative column')
    con.execute("""CREATE TEMP TABLE annual_comparison AS SELECT b.Stkcd symbol,b.Accper::DATE filing_period,
        make_date(year(b.Accper::DATE)-1,12,31) part,b.SubjectCode subject,
        try_cast(b.Fn04607 AS DECIMAL(30,2)) profit,try_cast(b.Fn04643 AS DECIMAL(30,2)) equity,b.src_member,b.src_start
        FROM FN_FN046 b WHERE b.DataSources='0' AND b.Typrep='C' AND b.SubjectCode IN ('11','15') AND month(b.Accper::DATE)=12
        QUALIFY count(*) OVER(PARTITION BY b.Stkcd,b.Accper,b.SubjectCode)=1""")
    con.execute("""INSERT INTO evidence SELECT f.security_id,f.part,f.term,d.pub,f.amount,'csmar_current_report_comparative',
        a.src_member,a.src_start,f.member FROM annual_comparison a JOIN dated f ON left(f.stock_code,6)=a.symbol AND f.part=a.part
        AND ((f.term='parent_equity' AND a.subject='11' AND a.equity=f.amount)
          OR (f.term='parent_profit' AND a.subject='11' AND a.profit=f.amount)
          OR (f.term='profit' AND a.subject='15' AND a.profit=f.amount))
        JOIN dates d ON d.symbol=a.symbol AND d.period=a.filing_period JOIN regular r ON r.symbol=a.symbol AND r.period=d.period
        JOIN FS_Combas b ON b.Stkcd=a.symbol AND b.Accper::DATE=d.period AND b.Typrep='A'
        WHERE b.IfCorrect='0' AND coalesce(b.DeclareDate,'')='' AND NOT f.undated
          AND NOT EXISTS (SELECT 1 FROM event_rows e WHERE e.security_id=f.security_id AND e.stated_period::DATE=d.period
                AND (e.state_role='A' OR e.state_role IS NULL))
        QUALIFY count(*) OVER(PARTITION BY f.security_id,f.term,f.part,d.pub)=1""")


def sector_supplements(lib,con):
    parts=[]
    for kind,prefix in SECTORS.items():
        for term,(base,field) in AMOUNTS.items():
            if term=='revenue':
                continue  # 金融营业总收入不可换成普通营业收入
            table=prefix+base.removeprefix('FS_Com')
            info=lib.catalog.get('csmar.'+table+'.'+field)
            if not info or info['unit']!='元' or len(info['source_definitions'])!=1:
                continue
            if lib.quality[table]['quarantined_csv'] or lib.quality[table]['grain']['rows_missing_key']:
                raise ValueError('incomplete sector source')
            parts.append(f"""SELECT f.security_id,f.part,f.term,f.pub,f.amount,'csmar_sector_statement' route,
                a.src_member member,a.src_start locator,f.member witness FROM dated f JOIN {table} a
                ON left(f.stock_code,6)=a.Stkcd AND a.EndDate::DATE=f.part AND f.term='{term}' AND a.Typrep='A'
                WHERE f.periodic AND f.pub IS NOT NULL AND f.flag='0' AND coalesce(f.declared,'')='' AND
                a.IfCorrect='0' AND coalesce(a.DeclareDate,'')='' AND f.correction_rows=0 AND
                nullif(a.InstitutionID,'') IS NOT NULL AND cast(a.{field} AS DECIMAL(30,2))=f.amount
                QUALIFY count(*) OVER(PARTITION BY f.security_id,f.part,f.term)=1""")
    if parts:
        con.execute('INSERT INTO evidence SELECT * FROM ('+' UNION ALL '.join(parts)+
                    ') x QUALIFY count(*) OVER(PARTITION BY security_id,part,term,pub)=1')


def build_history(settings,plan):
    r=FrozenReader(settings)
    parent=read(V3)
    v3=r.json(parent['sources'])
    catalog=v3['dependencies']['catalog']
    primary=read(PROJECT_ROOT/'config/financial_release_v3.json')
    journal=r.json(primary['core'])['field_journal']
    deps=dict(plan=plan,catalog=catalog,sources=parent['sources'],journal=journal,
              moutai=primary['audited_filing_cells'],policy=sha256(POLICY),engine=sha256(Path(__file__)))
    folder=settings.reports/NS/'history'/fingerprint(deps)
    def produce(out):
        with IndicatorLibrary(settings,catalog) as lib:
            con=lib.con
            con.fetchall()
            con.execute("SET threads=2")
            con.execute("SET memory_limit='2200MB'")
            con.execute('SET preserve_insertion_order=false')
            bind(con,'requested',[r.file(r.json(plan)['outputs']['requested'])])
            bind(con,'journal',[r.file(journal)])
            bind(con,'prior_facts',[r.file(v3['outputs']['facts'])])
            bind_dates(con)
            statements(lib,con)
            comparative_equity(lib,con)
            sector_supplements(lib,con)
            mapping=', '.join("('"+term+"','"+spec[0]+"')" for term,spec in TERMS.items())
            con.execute(f"""CREATE TEMP TABLE archived AS WITH grouped AS (SELECT n.security_id,n.part,n.term,
                j.disclosure_date::DATE AS pub,j.value AS amount,j.status,j.source,
                lead(j.disclosure_date::DATE) OVER(PARTITION BY n.security_id,n.part,n.term ORDER BY j.disclosure_date) AS last_pub
                FROM requested n JOIN (VALUES {mapping}) t(term,field) USING(term)
                JOIN journal j ON j.security_id=n.security_id AND j.field=t.field AND
                j.report_period=year(n.part)::VARCHAR||'q'||quarter(n.part)::VARCHAR)
                SELECT * FROM grouped WHERE status='valid' AND json_extract_string(source,'$.currency')='CNY'
                AND json_extract_string(source,'$.scope')='consolidated' AND json_extract_string(source,'$.accounting_standard')='PRC_CAS'
                AND json_extract_string(source,'$.document_sha256') IS NOT NULL AND
                ((term IN ('assets','parent_equity','liabilities') AND json_extract_string(source,'$.column')='current'
                     AND json_extract_string(source,'$.period_basis')='instant') OR (term NOT IN ('assets','parent_equity','liabilities')
                     AND json_extract_string(source,'$.period_basis')='ytd'))
                AND try_cast(json_extract_string(source,'$.usable_from') AS DATE)<=pub+1""")
            # 原始已公示的严格证据仅作补充。公告台账的同字段下一版本和 CSMAR 已知更正都截断有效区间。
            cells=[x for x in r.json(deps['moutai'])['original_cells'] if x['symbol']=='600519.SH' and
                   x['quarter']=='2022q4' and x['field']=='net_profit']
            if len(cells)!=2:
                raise ValueError('expected two dated Moutai versions')
            con.register('moutai',pd.DataFrame([(x['symbol'],x['day'],str(x['amount_cny']),x['sha256']) for x in cells],
                                               columns=['sid','day','amount','doc']))
            con.execute("""CREATE TEMP TABLE barriers AS SELECT DISTINCT security_id,part,term,pub FROM listed WHERE pub IS NOT NULL
                UNION SELECT security_id,part,term,event_day FROM corrections WHERE event_day IS NOT NULL
                UNION SELECT security_id,part,term,pub FROM archived UNION SELECT sid,DATE '2022-12-31','profit',day::DATE FROM moutai""")
            con.execute("""CREATE TEMP TABLE active AS SELECT e.security_id,e.part,e.term,e.pub+1 AS starts,e.pub,
                e.amount::DOUBLE amount,e.route,e.member,cast(e.locator AS VARCHAR) locator,e.witness,1 priority,
                (SELECT min(b.pub) FROM barriers b WHERE (b.security_id,b.part,b.term)=(e.security_id,e.part,e.term)
                    AND b.pub>e.pub) AS ends FROM evidence e
                UNION ALL SELECT a.security_id,a.part,a.term,a.pub+1,a.pub,a.amount,'archived_filing_cell',
                    json_extract_string(a.source,'$.document_sha256'),json_extract_string(a.source,'$.pdf_page'),
                    json_extract_string(a.source,'$.fact_id'),2,least(a.last_pub,(SELECT min(b.pub) FROM barriers b
                    WHERE (b.security_id,b.part,b.term)=(a.security_id,a.part,a.term) AND b.pub>a.pub)) FROM archived a
                UNION ALL SELECT sid,DATE '2022-12-31','profit',day::DATE+1,day::DATE,amount::DOUBLE,'verified_restatement',doc,
                    NULL,doc,0,lead(day::DATE) OVER(ORDER BY day) FROM moutai""")
            con.execute("""CREATE TEMP TABLE inherited AS SELECT f.security_id,f.period part,f.term,f.start_day starts,
                CASE WHEN f.old_amount IS NOT NULL THEN f.old_public ELSE f.proof_public END pub,
                CASE WHEN f.old_amount IS NOT NULL AND f.supplemental IS NOT NULL AND abs(f.old_amount-f.supplemental)>=0.005
                    THEN NULL ELSE coalesce(f.old_amount,f.supplemental) END amount,
                CASE WHEN f.old_amount IS NOT NULL THEN f.old_member ELSE f.proof_member END member,
                f.old_offset::VARCHAR locator,f.witness,
                lead(f.start_day) OVER(PARTITION BY f.security_id,f.period,f.term ORDER BY f.start_day)-1 AS last_used
                FROM prior_facts f JOIN requested n ON (f.security_id,f.period,f.term)=(n.security_id,n.part,n.term)""")
            con.execute("""INSERT INTO active SELECT f.security_id,f.part,f.term,f.starts,f.pub,f.amount,'v3_verified_component',
                f.member,f.locator,f.witness,3,least(f.last_used,(SELECT min(b.pub) FROM barriers b WHERE
                (b.security_id,b.part,b.term)=(f.security_id,f.part,f.term) AND b.pub>=f.starts)) FROM inherited f
                WHERE f.amount IS NOT NULL AND f.pub<f.starts""")
            # 每次切换含失效的 NULL 行。不同来源数值冲突时，先服从已排序的正式更正；
            # 其余仅取最近公开日，不能用今日最终值或平均单科目强行闭合。
            con.execute("""CREATE TEMP TABLE timeline AS WITH starts AS (
                SELECT security_id,part,term,starts FROM active UNION SELECT security_id,part,term,ends+1 FROM active
                WHERE ends IS NOT NULL), matching AS (
                SELECT t.*,a.pub,a.amount,a.route,a.member,a.locator,a.witness,a.priority,
                    dense_rank() OVER(PARTITION BY t.security_id,t.part,t.term,t.starts ORDER BY
                      (a.route='verified_restatement') DESC NULLS LAST,a.pub DESC NULLS LAST) choice
                FROM starts t LEFT JOIN active a ON (a.security_id,a.part,a.term)=(t.security_id,t.part,t.term)
                    AND a.starts<=t.starts AND (a.ends IS NULL OR t.starts<=a.ends)),
                top_rows AS (SELECT *,max(amount) OVER w-min(amount) OVER w AS spread,row_number() OVER
                    (PARTITION BY security_id,part,term,starts ORDER BY priority,route,member,locator) pick
                    FROM matching WHERE choice=1 WINDOW w AS (PARTITION BY security_id,part,term,starts))
                SELECT security_id,part,term,starts,pub,CASE WHEN spread<0.005 THEN amount END amount,
                    CASE WHEN spread>=0.005 THEN 'same_day_amount_conflict' WHEN amount IS NULL THEN 'version_expired' ELSE route END route,
                    member,locator,witness FROM top_rows WHERE pick=1""")
            outputs={k:out/(k+'.parquet') for k in ('facts','evidence','dates','lookup_audit','roa_native','roa_inventory')}
            save(con,'FROM timeline ORDER BY security_id,part,term,starts',outputs['facts'])
            save(con,'FROM active ORDER BY security_id,part,term,starts,priority',outputs['evidence'])
            save(con,'FROM dates ORDER BY symbol,period',outputs['dates'])
            save(con,"""SELECT n.security_id,n.part,n.term,n.target_periods,f.amount IS NOT NULL AS raw_present,
                f.pub first_disclosure,f.flag,f.declared,f.correction_rows,f.periodic,f.member,f.pos
                FROM requested n LEFT JOIN dated f USING(security_id,part,term) ORDER BY n.security_id,n.part,n.term""",outputs['lookup_audit'])
            # FI 的报告期可匹配，IAR 是报表公布日，不充当原生 FI 成品的逐版发布时间。
            info=lib.catalog['csmar.FI_T5.F050204C']
            if not lib.trusted['FI_T5'] or '上年同期期末' not in next(iter(info['source_definitions'].values()))['definition']:
                raise ValueError('different native ROA formula')
            save(con,"""WITH wanted AS (SELECT DISTINCT security_id,stock_code,part FROM requested WHERE term='profit')
                SELECT n.security_id,n.part,try_cast(f.F050204C AS DOUBLE) roa,d.pub statement_day,'CSMAR' source,
                    f.src_member member,f.src_start pos,NULL::DATE AS value_public_day,
                    'consolidated_or_single_substitution_requires_scope_check' scope_status
                FROM wanted n JOIN FI_T5 f ON f.Stkcd=left(n.stock_code,6) AND f.Accper::DATE=n.part
                LEFT JOIN dates d ON d.symbol=f.Stkcd AND d.period=n.part WHERE f.Typrep='A' AND f.Source='0'
                AND try_cast(f.F050204C AS DOUBLE) IS NOT NULL ORDER BY n.security_id,n.part""",outputs['roa_native'])
            local_roa=sum('ROA' in item['name'].upper() and 'TTM' in item['name'].upper() for item in lib.catalog.values())
            save(con,f"""SELECT 'CSMAR_catalog_ROA_TTM_named_fields' source,{local_roa} n UNION ALL
                SELECT 'archived_filing_journal_ROA_TTM',count(*) FROM journal WHERE lower(field) IN
                    ('roa_ttm','return_on_assets_ttm','consolidated_roa_ttm')""",outputs['roa_inventory'])
            stats=dict(csmar_rows=con.sql('SELECT count(*) FROM evidence').fetchall()[0][0],journal_cells=con.sql(
                'SELECT count(*) FROM archived').fetchall()[0][0],version_events=con.sql('SELECT count(*) FROM timeline').fetchall()[0][0])
        return outputs,stats
    with exclusive_file_lock(settings.state/'ml-finance-v4-history.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
