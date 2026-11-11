"""以当批 DES 和已冻结的实际披露日核验归母普通权益、季末市值参照。"""
from collections import defaultdict
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_indicator_library import IndicatorLibrary
from .csmar_indicator_pit import actual_release
from .bulk_month import fingerprint
from .lake import parquet_new, json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .style_cap_sources import PROTOCOL
from .style_panel import save
from .style_review import StyleReview

NAMESPACE='style_direct_cap_v2'
FI={'F100401A':'市净率(PB)','F100701A':'市净率母公司(PB)','F100801A':'市值A','F100802A':'市值B',
    'F101001A':'账面市值比A','F101002A':'账面市值比B'}
COMMON={'A003101000':'capital','A003102000':'premium','A003102101':'treasury','A003103000':'surplus',
        'A0f3104000':'risk_reserve','A003105000':'retained','A003106000':'translation',
        'A003107000':'old_loss','A0F3108000':'trade_reserve','A0F3109000':'special_reserve','A003111000':'oci'}
AMOUNTS={**COMMON,'A003112000':'instruments','A003112101':'preferred','A003112201':'perpetual',
        'A003112301':'other_child','A003100000':'parent','A003200000':'minority','A003000000':'equity',
        'A001000000':'assets','A002000000':'liabilities'}
MANUAL_NOTES={'F101002A':('财务指标分析 数据库说明书.pdf',84,'968f55f47033eac5749d28c2f02557e7e8ff37419ae22ce9398be56c2fedcf23'),
              'A0f3104000':('财务报表 数据库说明书.pdf',29,'dc21ba237fad2f1288359c8254461134e54a4eed2b134d8c02e369a89e274f60')}


def publication_dates(con):
    groups=[]
    queries=(('IAR_Rept','Annodt,Reptyp'),('IAR_Forecdt','Actudt'))
    for table,cols in queries:
        result=con.execute(f"""SELECT Stkcd,Accper,{cols},Sctcd,src_member,src_start FROM {table}
            WHERE Accper BETWEEN '2020-06-30' AND '2026-09-30'""")
        names=[v[0] for v in result.description]
        indexed=defaultdict(list)
        for row in result.fetchall():
            indexed[row[0],row[1]].append(dict(zip(names,row)))
        groups.append(indexed)
    dates=[]
    for symbol,p in sorted(groups[0].keys()|groups[1].keys()):
        if not symbol or not symbol.startswith(('0','3','6')):
            continue
        period=date.fromisoformat(p)
        day,reason,witness=actual_release(period,'1' if symbol.startswith('6') else '2',
                                         groups[0][symbol,p],groups[1][symbol,p])
        if day and not reason:
            dates.append((symbol,period,day,witness[0]['member'],witness[0]['offset']))
    return pd.DataFrame(dates,columns=['symbol','period','disclosed','date_member','date_offset'])


def bind_financial(con):
    # 所有金额保留到分。NULL 仍保留，只有核对“已列示各行之和”时才略过空行。
    parsed=', '.join(f'try_cast({code} AS DECIMAL(30,2)) AS {name}' for code,name in AMOUNTS.items())
    invalid=' OR '.join(f'({code} IS NOT NULL AND try_cast({code} AS DECIMAL(30,2)) IS NULL)' for code in AMOUNTS)
    con.execute(f"""CREATE TEMP TABLE financial_rows AS SELECT Stkcd AS symbol,Accper::DATE AS period,
        Typrep,src_member,src_start,IfCorrect,DeclareDate,{parsed},({invalid}) AS bad_number,
        count(*) OVER(PARTITION BY Stkcd,Accper,Typrep) AS copies FROM FS_Combas
        WHERE Accper BETWEEN '2020-06-30' AND '2026-09-30' AND Typrep IN ('A','B')""")
    ordinary='+'.join(('-' if n=='treasury' else '')+'coalesce('+n+',0)' for n in COMMON.values())
    con.execute(f"""CREATE TEMP VIEW checked_statements AS SELECT *,({ordinary}) AS displayed_ordinary,
        CASE WHEN Typrep='A' THEN parent ELSE equity END AS owners,
        copies=1 AND IfCorrect='0' AND coalesce(DeclareDate,'')='' AND NOT bad_number
        AND NOT EXISTS (SELECT 1 FROM event_rows e WHERE left(e.security_id,6)=f.symbol
             AND e.stated_period=f.period AND (e.ReportObject='1' OR e.ReportObject IS NULL)
             AND (e.state_role NOT IN ('B','C','D') OR e.state_role IS NULL)) AS clean,
        capital IS NOT NULL AND premium IS NOT NULL AND retained IS NOT NULL AND
        abs(assets-liabilities-equity)<=0.01 AND
        (Typrep='B' OR abs(equity-coalesce(minority,0)-parent)<=0.01) AND
        abs(owners-({ordinary}))<=0.01 AS reconciled,
        coalesce(preferred,0)=0 AND coalesce(perpetual,0)=0 AND coalesce(other_child,0)=0 AS children_blank_or_zero
        FROM financial_rows f""")
    cols=', '.join(f'try_cast({k} AS DOUBLE) AS {k}' for k in FI)
    con.execute(f"""CREATE TEMP TABLE valuation AS SELECT Stkcd symbol,Accper::DATE period,src_member AS fi_member,
        src_start AS fi_offset,{cols},count(*) OVER(PARTITION BY Stkcd,Accper) AS copies FROM FI_T10
        WHERE Source='0' AND Accper BETWEEN '2020-06-30' AND '2026-09-30'""")
    con.execute("""CREATE TEMP TABLE financial_scope AS SELECT a.symbol,a.period,a.src_member AS a_member,
        a.src_start AS a_offset,b.src_member AS b_member,b.src_start AS b_offset,a.clean AS a_clean,
        b.clean AS b_clean,(bad_parent.symbol IS NOT NULL) AS conflicting_parent_row,
        a.reconciled AS a_reconciled,b.reconciled AS b_reconciled,
        a.parent,a.capital,a.liabilities,a.assets,a.instruments,a.preferred,a.perpetual,a.other_child,
        a.displayed_ordinary,a.children_blank_or_zero,a.treasury IS NOT NULL AS treasury_reported,a.oci IS NOT NULL AS oci_reported,
        a.clean AND b.clean AND a.reconciled AND b.reconciled AND a.instruments IS NULL AND
        (b.instruments IS NULL OR b.instruments=0) AND a.children_blank_or_zero AND b.children_blank_or_zero AS inferred,
        coalesce(a.clean AND a.preferred>0,false) OR coalesce(b.clean AND b.preferred>0,false) AS stated_preferred,
        a.copies AS choices FROM checked_statements a LEFT JOIN checked_statements b
        ON a.symbol=b.symbol AND a.period=b.period AND b.Typrep='B' AND b.copies=1
        LEFT JOIN (SELECT DISTINCT symbol,period FROM checked_statements WHERE Typrep='B' AND copies>1) bad_parent
        ON a.symbol=bad_parent.symbol AND a.period=bad_parent.period
        WHERE a.Typrep='A' AND a.copies=1""")


def inspect_sources(settings):
    view=StyleReview(settings)
    r=view.r
    deps=dict(parent=view.pins['panel'],finance=view.pins['finance'],sector=view.panel['dependencies']['sector'],
              protocol=sha256(PROTOCOL),engine=sha256(Path(__file__)))
    folder=settings.reports/NAMESPACE/'sources'/fingerprint(deps)
    def produce(out):
        with IndicatorLibrary(settings) as lib:
            con=lib.con
            con.fetchall()
            for table in ('FI_T10','FS_Combas','IAR_Rept','IAR_Forecdt'):
                if not lib.trusted[table]:
                    raise ValueError('dictionary or table integrity changed: '+table)
            manuals=PROJECT_ROOT.parent/(PROJECT_ROOT.name+'.local')/'vendor_docs'/'csmar'
            for filename,_,expected in MANUAL_NOTES.values():
                if sha256(manuals/filename)!=expected:
                    raise ValueError('reviewed valuation manual changed')
            for key,name in FI.items():
                field=lib.catalog['csmar.FI_T10.'+key]
                if field['name']!=name or not (field['manual_refs'] or key in MANUAL_NOTES) or len(field['source_definitions'])!=1:
                    raise ValueError('unverified valuation field '+key)
            if any(lib.catalog['csmar.FS_Combas.'+k]['unit']!='元' and k not in MANUAL_NOTES for k in AMOUNTS):
                raise ValueError('unverified financial amount units')
            dates=publication_dates(con)
            con.register('disclosure',dates)
            bind_financial(con)
            con.read_parquet([str(r.file(view.month(m)['raw_characteristics'])) for m in view.panel['months']
                              if m[-2:] in ('03','06','09','12')]).project(
                              'stock_code,trade_date,plain_close,total_a_shares,total_shares,preferred_shares').create_view('reference_days')
            con.execute("""CREATE TEMP TABLE end_quote AS SELECT *,last_day(trade_date)::DATE AS period
                FROM reference_days QUALIFY trade_date=max(trade_date) OVER(PARTITION BY last_day(trade_date))""")
            # 季末净股权估值只用于确认价格口径和股数状态，报告公开以前不能充当信号日参照。
            con.execute("""CREATE TEMP TABLE anchors AS SELECT f.symbol,f.period,d.disclosed,d.date_member,d.date_offset,
                f.fi_member,f.fi_offset,a.a_member,a.a_offset, a.stated_preferred,a.a_clean,
                p.trade_date::DATE AS close_date,p.plain_close,p.total_a_shares,p.total_shares,
                f.F100701A,f.F100401A,f.F100801A,f.F100802A,f.F101001A,f.F101002A,
                a.parent,a.instruments,a.liabilities,a.capital,a.assets,
                f.F100801A-a.liabilities AS cap_a_less_liabilities,
                f.F100802A-a.liabilities AS cap_b_less_liabilities,
                f.F100701A*a.parent/nullif(a.capital,0) AS pb_implied_price,
                CASE WHEN p.plain_close>0 AND p.total_shares=p.total_a_shares AND p.total_a_shares>0
                         AND abs(cap_b_less_liabilities/(p.plain_close*p.total_shares)-1)<=0.00001
                    THEN cap_b_less_liabilities/p.plain_close
                     WHEN f.period<DATE '2021-01-01' AND pb_implied_price>0 AND a.capital>0 AND
                         abs(cap_b_less_liabilities/(pb_implied_price*a.capital)-1)<=0.00001 AND
                         abs(cap_a_less_liabilities/nullif(cap_b_less_liabilities,0)-1)<=0.00001
                    THEN cap_b_less_liabilities/pb_implied_price END AS implied_shares
                FROM valuation f JOIN financial_scope a USING(symbol,period) JOIN disclosure d USING(symbol,period)
                LEFT JOIN end_quote p ON left(p.stock_code,6)=f.symbol AND p.period=f.period
                WHERE f.copies=1""")
            controls=con.execute("""SELECT count(*) AS rows,count(distinct symbol) issuers,
                count_if(instruments<>0) AS nonzero_controls,count_if(instruments<>0 AND reconciled) AS false_zero,
                count_if(instruments<0) AS negative_controls FROM checked_statements
                WHERE Typrep='A' AND clean AND period>=DATE '2020-06-30'""").df().iloc[0].to_dict()
            if not controls['nonzero_controls'] or controls['false_zero']:
                raise ValueError('ordinary equity subtraction fails known instrument control')
            files={k:out/(k+'.parquet') for k in ('statements','anchors')}
            # 季报只有合并表时，前期单表佐证必须在本次披露前已公开。取最近实际单表，包括其失败状态。
            save(con,"""WITH recent AS (SELECT f.symbol,f.period,d.disclosed,f.inferred FROM financial_scope f
                JOIN disclosure d USING(symbol,period) WHERE f.b_member IS NOT NULL OR f.conflicting_parent_row),
                latest AS (SELECT f.*,d.disclosed,p.period previous_dual_period,p.disclosed previous_dual_day,
                    p.inferred previous_dual_ok FROM financial_scope f LEFT JOIN disclosure d USING(symbol,period)
                    LEFT JOIN LATERAL (SELECT * FROM recent h WHERE h.symbol=f.symbol AND h.period<f.period
                        AND h.disclosed<=d.disclosed AND h.period>=f.period-INTERVAL '1 year'
                        ORDER BY h.period DESC LIMIT 1) p ON true)
                SELECT *,CASE WHEN inferred THEN 'two_current_statements'
                    WHEN b_member IS NULL AND NOT conflicting_parent_row AND a_clean AND a_reconciled AND instruments IS NULL AND children_blank_or_zero
                       THEN CASE WHEN treasury_reported AND oci_reported THEN 'current_signed_components'
                                 WHEN previous_dual_ok THEN 'current_reconciled_prior_dual' END END AS ordinary_proof
                FROM latest ORDER BY symbol,period""",files['statements'])
            save(con,'FROM anchors ORDER BY symbol,period',files['anchors'])
            files['dictionary']=out/'dictionary.json'
            json_new(files['dictionary'],dict(catalog=lib.release['id'],wide=lib.wide['id'],
                columns={k:lib.catalog['csmar.FI_T10.'+k] for k in FI},
                cases={k:int(v) for k,v in controls.items()},formula_fields=AMOUNTS,manual_page_checks=MANUAL_NOTES))
        return files,dict(disclosure_rows=len(dates))
    with exclusive_file_lock(settings.state/'style-cap-sources-v2.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
