"""V3 的逐科目时间区间。公开时间、版本终止事件和本次取得时间分开保存。"""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_indicator_library import IndicatorLibrary
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .style_cap_panel import PINS
from .style_coverage_filings import NAME
from .style_panel import save
from .style_review import StyleReview

PROTOCOL = PROJECT_ROOT/'config/style_coverage_v3.json'
RELEASE = PROJECT_ROOT/'config/style_coverage_release_v3.json'
# Panda 列、CSMAR 表及元字段；只对具名合并当期报表作交叉核对。
TERMS = {
    'profit': ('net_profit','FS_Comins','B002000000'),
    'parent_profit': ('parent_profit','FS_Comins','B002000101'),
    'revenue': ('revenue','FS_Comins','B001101000'),
    'ocf': ('operating_cashflow','FS_Comscfd','C001000000'),
    'assets': ('total_assets','FS_Combas','A001000000'),
    'liabilities': ('total_liabilities','FS_Combas','A002000000'),
    'parent_equity': ('parent_equity','FS_Combas','A003100000'),
}


def bind(con, name, paths):
    con.read_parquet([str(p) for p in paths], union_by_name=True).create_view(name,replace=True)


def financial_sector_books(lib,con,path):
    """金融专表二次核准。非普通工具、无法说明的专表科目和不闭合的权益均不通过。"""
    tables={'bank':'FS_BCombas','broker':'FS_SCombas','insurance':'FS_ICombas','diversified':'FS_Dcombas'}
    checks=[]
    for kind,table in tables.items():
        stats=lib.quality[table]
        if (stats['date_field']!='EndDate' or stats['grain']['rows_missing_key'] or stats['quarantined_csv']
                or any(e['table']==table for e in lib.wide['failed'])):
            raise ValueError('incomplete sector statement '+table)
        amount=lambda code: f'cast({code} AS DECIMAL(30,2))'
        ordinary=['A003101000','A003102000','A003103000','A003105000','A003111000','A0F3104000','A003106000']
        if 'csmar.'+table+'.A0F3108000' in lib.catalog:
            ordinary.append('A0F3108000')
        for field in ordinary+['A003100000','A003112000','A003110000','A003199000']:
            info=lib.catalog['csmar.'+table+'.'+field]
            if (info['unit']!='元' or info['printed_types']!=[['N',20,2]] or len(info['source_definitions'])!=1):
                raise ValueError('unknown sector book unit '+field)
        components='+'.join('coalesce('+amount(f)+',0)' for f in ordinary)+'-coalesce('+amount('A003110000')+',0)'
        checks.append(f"""SELECT '{kind}' kind,Stkcd symbol,EndDate::DATE period,src_member member,src_start row_offset,
            {amount('A003100000')} AS parent,({components}) AS ordinary,{amount('A003112000')} AS instruments,
            ({amount('A003101000')} IS NOT NULL AND {amount('A003102000')} IS NOT NULL AND
            {amount('A003105000')} IS NOT NULL AND coalesce({amount('A003199000')},0)=0 AND
            coalesce({amount('A003107000')},0)=0 AND coalesce({amount('A003112101')},0)=0 AND
            coalesce({amount('A003112201')},0)=0 AND IfCorrect='0' AND coalesce(DeclareDate,'')='') AS complete
            FROM {table} WHERE Typrep='A' QUALIFY count(*) OVER(PARTITION BY Stkcd,EndDate)=1""")
    con.execute('CREATE TEMP TABLE sector_rows AS '+' UNION ALL '.join(checks))
    controls=con.execute("""SELECT count_if(instruments<>0),count_if(instruments<>0 AND complete AND abs(parent-ordinary)<0.005)
        FROM sector_rows""").fetchone()
    if not controls[0] or controls[1]:
        raise ValueError(('unexplained nonordinary instrument in sector controls',controls))
    save(con,"""SELECT s.kind,s.symbol,s.period,b.disclosed,s.ordinary,s.member,s.row_offset
        FROM sector_rows s JOIN books b USING(symbol,period) WHERE s.complete AND b.a_clean AND b.ordinary_proof IS NOT NULL
        AND coalesce(s.instruments,0)=0 AND abs(s.parent-s.ordinary)<0.005 AND abs(s.parent-b.parent)<0.005
        AND abs(s.ordinary-b.displayed_ordinary)<0.005 ORDER BY s.symbol,s.period,s.kind""",path)
    return controls


def create_sources(settings, filings):
    v = StyleReview(settings)
    r = v.r
    cap = read(PINS)
    dep = dict(v1=v.pins['finance'],four=read(PROJECT_ROOT/'config/csmar_four_age_release_v1.json')['panel'],
               statements=cap['sources'],core=read(PROJECT_ROOT/'config/financial_release_v3.json')['core'],
               repair=read(PROJECT_ROOT/'config/financial_repair_release_v2.json')['core'],
               catalog=r.json(v.panel['dependencies']['sector'])['dependencies']['catalog'],
               policy=sha256(PROTOCOL),filings=filings,engine=sha256(Path(__file__)))
    folder = settings.reports/NAME/'sources'/fingerprint(dep)

    def produce(out):
        with IndicatorLibrary(settings,dep['catalog']) as lib:
            con = lib.con
            con.fetchall()
            for key,(_,table,code) in TERMS.items():
                field = lib.catalog['csmar.'+table+'.'+code]
                if not lib.trusted[table] or field['unit']!='元' or len(field['source_definitions'])!=1:
                    raise ValueError('unverified source field '+key)
            bind(con,'panda',[r.file(p['file']) for p in r.json(dep['core'])['partitions']])
            bind(con,'audited',[r.file(r.json(dep['repair'])['outputs']['field_events'])])
            scope = r.json(dep['statements'])['outputs']
            bind(con,'books',[r.file(scope['statements'])])
            bind(con,'anchors',[r.file(scope['anchors'])])
            raw = r.json(r.json(filings)['facts'])['rows']
            cols = ['security_id','period','day','amount','document','page','url','received_at','mode']
            con.register('ordinary_pdf',pd.DataFrame(raw,columns=cols))
            ledger = [r.file(r.json(shard)['outputs']['terms']) for k in ('v1','four')
                      for shard in r.json(dep[k])['shards']]
            bind(con,'ledger',ledger)
            con.execute("""CREATE TEMP TABLE old_terms AS SELECT security_id,period::DATE period,term,first_used::DATE start_day,
                CASE WHEN count(DISTINCT json_extract_string(detail,'$.value'))=1 AND count_if(reason IS NOT NULL)=0
                    THEN min(try_cast(json_extract_string(detail,'$.value') AS DOUBLE)) END amount,
                max(try_cast(json_extract_string(detail,'$.public_day') AS DATE)) public_day,
                min(json_extract_string(detail,'$.source_member')) member,
                min(try_cast(json_extract_string(detail,'$.source_offset') AS BIGINT)) row_offset
                FROM ledger WHERE term IN ('profit','ocf','revenue','assets','liabilities','parent_equity','parent_profit')
                GROUP BY ALL""")
            # 一个正式披露日期由两个日期表的一致记录或唯一有值的实际日期提供。
            con.execute("""CREATE TEMP TABLE actual AS WITH dates AS (
                SELECT Stkcd symbol,Accper::DATE period,Annodt::DATE AS day,
                  Reptyp=cast(quarter(Accper::DATE) AS VARCHAR) matches FROM IAR_Rept
                  WHERE Sctcd=CASE WHEN starts_with(Stkcd,'6') THEN '1' ELSE '2' END
                UNION ALL SELECT Stkcd,Accper::DATE,try_cast(Actudt AS DATE),true FROM IAR_Forecdt
                  WHERE Sctcd=CASE WHEN starts_with(Stkcd,'6') THEN '1' ELSE '2' END)
                SELECT symbol,period,min(day) disclosed FROM dates GROUP BY ALL
                HAVING count(distinct day)=1 AND min(day)>=period AND bool_and(matches)""")
            sections = []
            for term,(panda,table,code) in TERMS.items():
                sections.append(f"""SELECT Stkcd symbol,Accper::DATE period,'{term}' term,
                    '{panda}' field,try_cast({code} AS DOUBLE) final,IfCorrect,DeclareDate,
                    src_member member,src_start row_offset FROM {table} WHERE Typrep='A'
                    QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
            con.execute('CREATE TEMP TABLE fs AS '+' UNION ALL '.join(sections))
            con.execute("""CREATE TEMP TABLE regular AS SELECT DISTINCT Stkcd symbol,Accper::DATE period
                FROM FI_T1 WHERE Typrep='A' AND Source='0'""")
            con.execute("""CREATE TEMP TABLE alerts AS SELECT left(security_id,6) symbol,stated_period::DATE period,
                min(event_day::DATE) AS first_alert,count_if(event_day IS NULL) AS undated FROM event_rows
                WHERE state_role='A' OR state_role IS NULL GROUP BY ALL""")
            bind_panda = ','.join(sorted({x[0] for x in TERMS.values()}))
            con.execute(f"""CREATE TEMP TABLE native AS SELECT security_id,stock_code,report_end::DATE period,
                announced_on::DATE AS day,if_adjusted,balance_check,reported_currency,reported_unit,accounting_standard,
                current_assets,current_liabilities,version_id,retrieved_at,
                count(*) OVER(PARTITION BY security_id,report_end,announced_on) choices,
                lead(announced_on::DATE) OVER(PARTITION BY security_id,report_end ORDER BY announced_on,version_id) next_day,
                {bind_panda} FROM panda""")
            con.execute(f"""CREATE TEMP TABLE observation AS UNPIVOT native ON {bind_panda}
                INTO NAME field VALUE amount""")
            # 不用未经核实的 Panda 期末资产兜底。通用模板须通过资产负债平衡，
            # 同日实际公告、合并 CSMAR 同科目精确到分，原始未调整版本仅到下一版本为止。
            con.execute("""CREATE TEMP TABLE corroborated AS SELECT n.security_id,f.period,f.term,n.day public_day,
                n.amount,f.final,f.member,f.row_offset,n.version_id,n.retrieved_at,
                least(n.next_day,a.first_alert,
                    (SELECT min(try_cast(d AS DATE)) FROM unnest(string_split(f.DeclareDate,',')) dates(d))) AS last_day
                FROM observation n JOIN fs f ON left(n.stock_code,6)=f.symbol AND n.period=f.period AND n.field=f.field
                JOIN actual u ON u.symbol=f.symbol AND u.period=f.period AND u.disclosed=n.day
                JOIN regular z ON z.symbol=f.symbol AND z.period=f.period
                LEFT JOIN alerts a ON a.symbol=f.symbol AND a.period=f.period
                LEFT JOIN audited j ON j.security_id=n.security_id AND j.report_period=strftime(n.period,'%Y')||'q'||quarter(n.period)::VARCHAR
                    AND j.field=n.field AND j.day=n.day
                WHERE n.if_adjusted=0 AND n.choices=1 AND n.current_assets IS NOT NULL AND n.current_liabilities IS NOT NULL
                  AND n.balance_check='pass' AND n.reported_currency IN ('unspecified_by_supplier','CNY')
                  AND n.reported_unit IN ('unspecified_by_supplier','元')
                  AND n.accounting_standard IN ('unspecified_by_supplier','PRC_CAS')
                  AND coalesce(j.field_guard,'')='' AND coalesce(a.undated,0)=0 AND n.security_id=n.stock_code
                  AND abs(n.amount-f.final)<0.005 AND f.term<>'assets'
                  AND ((f.IfCorrect='0' AND coalesce(f.DeclareDate,'')='') OR
                       (f.IfCorrect='1' AND regexp_full_match(f.DeclareDate,'[0-9]{4}-[0-9]{2}-[0-9]{2}(,[0-9]{4}-[0-9]{2}-[0-9]{2})*')))
                  AND (last_day IS NULL OR last_day>n.day)""")
            con.execute("""CREATE TEMP TABLE official AS SELECT security_id,last_day(make_date(left(report_period,4)::INT,
                    3*right(report_period,1)::INT,1)) period,
                CASE field WHEN 'total_assets' THEN 'assets' WHEN 'net_profit' THEN 'profit' ELSE 'ocf' END term,
                day public_day,strict_value amount,strict_proof proof,
                lead(day) OVER(PARTITION BY security_id,report_period,field ORDER BY day) last_day,
                strict_status,field_guard FROM audited""")
            # 本轮只重用严格历史链的本期列，绝不把期初或未复核的比较列当成期末。
            con.execute("""CREATE TEMP TABLE proof AS SELECT security_id,period,term,public_day+1 AS start_day,
                      last_day,public_day,amount,'two_sources_at_initial_filing' AS route,
                      member,row_offset,version_id AS witness FROM corroborated
                UNION ALL SELECT o.security_id,o.period,o.term,o.public_day+1,least(o.last_day,a.first_alert,
                      (SELECT min(try_cast(d AS DATE)) FROM unnest(string_split(f.DeclareDate,',')) days(d))),
                      o.public_day,o.amount,'original_filing_cell',
                      json_extract_string(proof,'$.document_sha256'),try_cast(json_extract_string(proof,'$.pdf_page') AS BIGINT),
                      json_extract_string(proof,'$.fact_id') FROM official o
                      LEFT JOIN alerts a ON a.symbol=left(o.security_id,6) AND a.period=o.period
                      LEFT JOIN fs f ON f.symbol=left(o.security_id,6) AND f.period=o.period AND f.term=o.term
                      WHERE strict_status='valid' AND coalesce(a.undated,0)=0
                      AND coalesce(field_guard,'')='' AND json_extract_string(proof,'$.column')='current'
                      AND json_extract_string(proof,'$.scope')='consolidated' AND json_extract_string(proof,'$.currency')='CNY'
                      AND try_cast(json_extract_string(proof,'$.usable_from') AS DATE)<=public_day+1
                UNION ALL SELECT p.security_id,p.period::DATE,'ordinary_profit',p.day::DATE+1,
                    least(a.first_alert,(SELECT min(try_cast(d AS DATE)) FROM unnest(string_split(f.DeclareDate,',')) days(d))),
                    p.day::DATE,CASE WHEN p.mode='distribution' THEN f.final-p.amount::DOUBLE ELSE p.amount::DOUBLE END,
                    CASE WHEN p.mode='distribution' THEN 'filing_itemized_distribution' ELSE 'reported_ordinary_profit' END,
                    p.document,p.page::BIGINT,p.url
                    FROM ordinary_pdf p JOIN actual u ON u.symbol=left(p.security_id,6) AND u.period=p.period::DATE AND u.disclosed=p.day::DATE
                    JOIN fs f ON f.symbol=u.symbol AND f.period=u.period AND f.term='parent_profit'
                    LEFT JOIN alerts a ON a.symbol=u.symbol AND a.period=u.period
                    WHERE coalesce(a.undated,0)=0 AND f.IfCorrect='0' AND coalesce(f.DeclareDate,'')='' AND f.final IS NOT NULL
                      AND (p.mode='distribution' OR abs(p.amount::DOUBLE-f.final)<0.005)""")
            # 核定的原值终止与新值起点都进入日历；旧金额优先，两个新来源冲突则不补。
            con.execute("""CREATE TEMP TABLE facts AS WITH starts AS (
                SELECT security_id,period,term,start_day FROM old_terms UNION SELECT security_id,period,term,start_day FROM proof
                UNION SELECT security_id,period,term,last_day+1 FROM proof WHERE last_day IS NOT NULL),
                states AS (SELECT s.*,o.amount old_amount,o.member old_member,o.row_offset old_offset,o.public_day old_public
                    FROM starts s ASOF LEFT JOIN old_terms o ON s.security_id=o.security_id AND s.period=o.period
                    AND s.term=o.term AND s.start_day>=o.start_day)
                SELECT s.*,CASE WHEN count(distinct p.amount)=1 THEN min(p.amount) END supplemental,
                    arg_min(p.route,CASE p.route WHEN 'original_filing_cell' THEN 0 ELSE 1 END) route,
                    max(p.public_day) proof_public,min(p.member) proof_member,min(p.witness) witness
                FROM states s LEFT JOIN proof p ON p.security_id=s.security_id AND p.period=s.period AND p.term=s.term
                    AND p.start_day<=s.start_day AND (p.last_day IS NULL OR s.start_day<=p.last_day)
                GROUP BY ALL""")
            files={k:out/(k+'.parquet') for k in ('facts','evidence','quarter_checks','ordinary_raw','financial_raw','sector_books')}
            controls=financial_sector_books(lib,con,files['sector_books'])
            save(con,'FROM facts ORDER BY security_id,period,term,start_day',files['facts'])
            save(con,'FROM proof ORDER BY security_id,period,term,start_day,route',files['evidence'])
            save(con,'FROM ordinary_pdf ORDER BY security_id,period,day',files['ordinary_raw'])
            save(con,"""SELECT symbol,period,term,final,member,row_offset FROM fs UNION ALL
                SELECT left(p.security_id,6),p.period::DATE,'ordinary_profit',
                    CASE WHEN p.mode='distribution' THEN f.final-p.amount::DOUBLE ELSE p.amount::DOUBLE END,
                    p.document,p.page::BIGINT FROM ordinary_pdf p
                LEFT JOIN fs f ON f.symbol=left(p.security_id,6) AND f.period=p.period::DATE AND f.term='parent_profit'
                QUALIFY count(*) OVER(PARTITION BY p.security_id,p.period)=1 ORDER BY symbol,period,term""",files['financial_raw'])
            save(con,"""SELECT a.symbol,a.period,a.disclosed,c.public_day,c.last_day,a.implied_shares,
                a.fi_member,a.fi_offset,a.a_member,a.a_offset,c.version_id,c.member AS liabilities_member
                FROM anchors a JOIN corroborated c ON left(c.security_id,6)=a.symbol AND c.period=a.period
                AND c.term='liabilities' AND c.public_day=a.disclosed AND c.amount=a.liabilities
                WHERE NOT a.a_clean AND a.implied_shares>0 AND a.total_a_shares=a.total_shares
                  AND NOT coalesce(a.stated_preferred,false) ORDER BY a.symbol,a.period""",files['quarter_checks'])
            return files,dict(proofs=con.execute('SELECT count(*) FROM proof').fetchone()[0],
                              nonzero_sector_instrument_controls=controls[0],false_zero=controls[1])
    with exclusive_file_lock(settings.state/'style-coverage-v3-sources.lock'):
        checkpoint(settings,r,folder,dep,produce)
    return file_reference(settings,folder/'manifest.json')
