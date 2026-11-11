"""将金额、普通股利润和公告失效点投影到原报告状态。不改变旧候选或报告年龄。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .market_month import file_reference
from .style_coverage_filings import NAME
from .style_coverage_sources import bind
from .style_panel import save

ROLES = {
    'asset':('assets','current'), 'asset_py':('assets','prior'), 'debt':('liabilities','current'),
    'income':('revenue','current'), 'income_py':('revenue','prior'), 'cash':('ocf','current'),
    'net':('profit','current'), 'net_fy':('profit','annual'), 'net_py':('profit','prior'),
    'parent':('parent_profit','current'), 'parent_fy':('parent_profit','annual'), 'parent_py':('parent_profit','prior'),
    'equity':('parent_equity','current'), 'equity_py':('parent_equity','prior'),
    'ordinary':('ordinary_profit','current'), 'ordinary_fy':('ordinary_profit','annual'),
    'ordinary_py':('ordinary_profit','prior'),
}


def build_states(settings,v,source):
    r = v.r
    deps = dict(source=source,v1=v.pins['panel'],engine=sha256(Path(__file__)))
    folder = settings.mart/NAME/'states'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'2400MB'}) as con:
            files = r.json(source)['outputs']
            for k in ('facts','financial_raw'):
                bind(con,k,[r.file(files[k])])
            bind(con,'frozen',[r.file(v.month(m)['raw_characteristics']) for m in v.panel['months']])
            con.execute("""CREATE TEMP TABLE spans AS SELECT security_id,report_period AS period,state_day,
                min(trade_date::DATE) lo,max(trade_date::DATE) hi FROM frozen
                WHERE report_period IS NOT NULL AND state_day IS NOT NULL GROUP BY ALL""")
            values = ','.join(f"('{alias}','{term}','{part}')" for alias,(term,part) in ROLES.items())
            con.execute(f"""CREATE TEMP TABLE needed AS SELECT s.*,x.role,x.term,CASE x.span
                  WHEN 'current' THEN period WHEN 'prior' THEN (period-INTERVAL '1 year')::DATE
                  ELSE make_date(year(period)-1,12,31) END part FROM spans s CROSS JOIN
                  (VALUES {values}) x(role,term,span) WHERE x.span='current' OR x.span='prior' OR month(period)<>12""")
            con.execute("""CREATE TEMP TABLE ticks AS SELECT security_id,period,state_day,lo tick FROM spans UNION
                SELECT n.security_id,n.period,n.state_day,b.start_day FROM needed n JOIN facts b ON
                b.security_id=n.security_id AND b.term=n.term AND b.period=n.part AND b.start_day BETWEEN n.lo AND n.hi""")
            con.execute("""CREATE TEMP TABLE components AS SELECT n.security_id,n.period,n.state_day,t.tick,
                n.role,n.term,n.part,b.start_day,b.old_public,b.proof_public,b.old_member,b.old_offset,
                b.proof_member,b.witness,b.route,b.old_amount,b.supplemental,f.final,
                CASE WHEN b.old_amount IS NOT NULL AND b.supplemental IS NOT NULL AND abs(b.old_amount-b.supplemental)>=0.005
                     THEN NULL ELSE coalesce(b.old_amount,b.supplemental) END checked
                FROM ticks t JOIN needed n USING(security_id,period,state_day)
                LEFT JOIN financial_raw f ON f.symbol=left(n.security_id,6) AND n.part=f.period AND n.term=f.term
                ASOF LEFT JOIN facts b ON b.security_id=n.security_id AND b.term=n.term AND b.period=n.part AND t.tick>=b.start_day""")
            slots = []
            for role in ROLES:
                slots.extend([f"max(checked) FILTER(WHERE role='{role}') AS {role}",
                              f"bool_or(supplemental IS NOT NULL) FILTER(WHERE role='{role}') AS proof_{role}",
                              f"max(coalesce(final,supplemental)) FILTER(WHERE role='{role}') AS raw_{role}"])
            files = {k:out/(k+'.parquet') for k in ('states','components')}
            save(con,'SELECT security_id,period,state_day,tick,'+','.join(slots)+
                 ' FROM components GROUP BY ALL ORDER BY security_id,state_day,tick',files['states'])
            save(con,"SELECT * FROM components WHERE old_amount IS NOT NULL OR supplemental IS NOT NULL "
                 "ORDER BY security_id,state_day,tick,role",files['components'])
            return files,dict(periods=con.execute('SELECT count(*) FROM spans').fetchone()[0])
    checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
