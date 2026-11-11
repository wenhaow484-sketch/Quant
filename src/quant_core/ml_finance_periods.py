"""按研究信号重放各报告期及组成金额，一个期间可供多个因子及回退列共用。"""
from pathlib import Path
from math import isfinite

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_history import SECTORS
from .ml_finance_plan import NS,POLICY,qend
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import save


def roles():
    slots={}
    for prefix,term in [('parent','parent_profit'),('net','profit')]:
        for i in range(5):
            slots[f'{prefix}{i}']=(term,qend('w.period',i))
        slots[prefix+'_fy']=(term,'make_date(year(w.period)-1,12,31)')
    for key,term in [('assets','assets'),('equity','parent_equity'),('income','revenue')]:
        slots[key]=(term,'w.period')
        slots[key+'_py']=(term,qend('w.period',4))
    slots['liabilities']=('liabilities','w.period')
    slots['ocf']=('ocf','w.period')
    return slots


def ttm_sql(prefix):
    base=f"CASE WHEN month(period)=12 THEN {prefix}0 ELSE {prefix}0+{prefix}_fy-{prefix}4 END"
    quarters=[]
    for i in range(4):
        end=qend('period',i)
        quarters.append(f"CASE WHEN quarter({end})=1 THEN {prefix}{i} ELSE {prefix}{i}-{prefix}{i+1} END")
    return base,quarters


def public_roa_pair(records,day):
    """只接收同一个键、相同公式、明确合并范围的已公布成品。不同供应商的快照日不决定修订先后。"""
    rows=[r for r in records if r['public_day'] is not None and r['public_day']<day and
          r['scope']=='consolidated' and r['basis']=='ttm_mean_corresponding_closes' and
          r['unit']=='decimal' and r['currency']=='CNY' and r['complete'] and r['source'] and
          pd.notna(r['value']) and isfinite(r['value'])]
    if not rows:
        return None
    if len({(r['security_id'],r['period']) for r in rows})!=1:
        raise ValueError('different ROA identities or fiscal periods')
    # 已明确替代关系的更正，取有向链的最后一个值，不能将改前和改后取均值。
    versions={r['version']:r for r in rows}
    superseded={r['supersedes'] for r in rows if pd.notna(r.get('supersedes')) and r['supersedes'] in versions
                and versions[r['supersedes']]['public_day']<=r['public_day']}
    active=[r for r in rows if r['version'] not in superseded]
    if len(active)==1 and superseded:
        a=active[0]
        return (a['value'],'ordered_revision',a,None)
    if len(active)!=2 or active[0]['source']==active[1]['source']:
        return None
    a,b=sorted(active,key=lambda r:r['source'])
    return ((a['value']+b['value'])/2,'two_published_roas',a,b)


def classify(con,reader,catalog):
    wide=reader.json(reader.json(catalog)['dependencies']['wide'])
    parts=[]
    for kind,prefix in SECTORS.items():
        # 已登记的金融专表身份，保留每个期间及机构号，避免跨模板拼接。
        for suffix in ('bas','ins','scfd','scfi'):
            table=prefix+suffix
            bind(con,table,[reader.file(v['parquet']) for v in wide['parts'][table].values()])
            parts.append(f"SELECT Stkcd symbol,EndDate::DATE period,'{kind}' kind,nullif(InstitutionID,'') entity "
                         f"FROM {table} WHERE Typrep='A'")
    con.execute("""CREATE TEMP TABLE templates AS SELECT symbol,period,
        CASE WHEN count(distinct kind)=1 THEN min(kind) ELSE 'ambiguous' END kind,
        CASE WHEN count(distinct entity)=1 AND count_if(entity IS NULL)=0 THEN min(entity) END entity
        FROM ("""+' UNION ALL '.join(parts)+') s GROUP BY ALL')


def build_periods(settings,plan,history):
    r=FrozenReader(settings)
    h=r.json(history)
    deps=dict(plan=plan,history=history,catalog=h['dependencies']['catalog'],policy=sha256(POLICY),engine=sha256(Path(__file__)))
    folder=settings.mart/NS/'periods'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
            po=r.json(plan)['outputs']
            for name,ref in [('evaluations',po['evaluations']),('facts',h['outputs']['facts']),('dates',h['outputs']['dates']),
                             ('native_roa',h['outputs']['roa_native']),('journal',h['dependencies']['journal'])]:
                bind(con,name,[r.file(ref)])
            classify(con,r,deps['catalog'])
            con.execute("""CREATE TEMP TABLE windows AS SELECT e.security_id,e.stock_code,e.period,d.pub AS disclosed,
                coalesce(x.kind,'general_only') kind,x.entity,greatest(min(e.lo),d.pub+1) lo,
                least(max(e.hi),e.period+250) hi FROM evaluations e JOIN dates d ON d.symbol=left(e.stock_code,6) AND d.period=e.period
                LEFT JOIN templates x ON x.symbol=d.symbol AND x.period=e.period
                GROUP BY e.security_id,e.stock_code,e.period,d.pub,x.kind,x.entity HAVING lo<=hi""")
            fields=roles()
            slots=[f"SELECT w.*,'{role}' role,'{term}' term,{part} part FROM windows w" for role,(term,part) in fields.items()]
            con.execute("""CREATE TEMP TABLE needed AS SELECT n.*,
                n.kind<>'ambiguous' AND coalesce(t.kind,'general_only')=n.kind AND (n.kind='general_only' OR t.entity=n.entity AND n.entity IS NOT NULL)
                AS compatible FROM ("""+' UNION ALL '.join(slots)+""") n LEFT JOIN templates t
                ON t.symbol=left(n.stock_code,6) AND t.period=n.part""")
            con.execute("""CREATE TEMP TABLE ticks AS SELECT security_id,period,lo tick FROM windows UNION
                SELECT n.security_id,n.period,f.starts FROM needed n JOIN facts f ON
                (n.security_id,n.part,n.term)=(f.security_id,f.part,f.term) AND f.starts BETWEEN n.lo AND n.hi""")
            con.execute("""CREATE TEMP TABLE components AS SELECT n.security_id,n.period,n.kind,n.entity,n.disclosed,n.hi through_day,t.tick,
                n.role,n.part,n.term,f.pub,f.starts,f.member,f.locator,f.witness,f.route,n.compatible,
                CASE WHEN n.compatible AND f.pub<t.tick THEN cast(f.amount AS DECIMAL(32,2)) END amount
                FROM ticks t JOIN needed n USING(security_id,period) ASOF LEFT JOIN facts f ON
                (n.security_id,n.part,n.term)=(f.security_id,f.part,f.term) AND t.tick>=f.starts""")
            cols=', '.join(f"max(amount) FILTER(WHERE role='{k}') AS {k}" for k in fields)
            corrections=[]
            groups={k:[k] for k in ('equity','equity_py','assets','assets_py','ocf','net0','liabilities','income','income_py')}
            groups.update(parent=['parent0','parent4','parent_fy'],net=['net0','net4','net_fy'])
            for family,required in groups.items():
                names=','.join("'"+v+"'" for v in required)
                calendar=f" AND (quarter(period)<>4 OR role='{family}0')" if family in ('parent','net') else ''
                corrections.append(f"max(pub) FILTER(WHERE amount IS NOT NULL AND role IN ({names}) AND "
                    "route IN ('verified_restatement','csmar_published_terminal','csmar_closed_correction_chain')"+
                    calendar+") AS revised_"+family)
            con.execute(f"""CREATE TEMP TABLE matrix AS SELECT security_id,period,kind,entity,disclosed,tick,{cols},
                {','.join(corrections)},max(through_day) through_day,
                max(pub) FILTER(WHERE amount IS NOT NULL) max_component_pub,
                bool_or(route IN ('csmar_closed_correction_chain','csmar_published_terminal','verified_restatement')
                     AND amount IS NOT NULL) has_revision
                FROM components GROUP BY security_id,period,kind,entity,disclosed,tick""")
            computations=[]
            for family in ('parent','net'):
                standard,quarters=ttm_sql(family)
                computations.append(standard+' AS '+family+'_standard')
                computations.extend(f'{expr} AS {family}_q{i}' for i,expr in enumerate(quarters))
            con.execute('CREATE TEMP VIEW split AS SELECT *,'+','.join(computations)+' FROM matrix')
            con.execute("""CREATE TEMP VIEW curves AS SELECT *,parent_q0+parent_q1+parent_q2+parent_q3 AS parent_four,
                net_q0+net_q1+net_q2+net_q3 AS net_four FROM split""")
            # 两个源必须各有完整原始 ROA、独立时钟及同一公式。原生 FI 的发布时钟未知时不能借用 IAR。
            con.execute("""CREATE TEMP TABLE published_ratios AS SELECT DISTINCT security_id,part AS period,value_public_day AS public_day,
                source,member||'@'||pos::VARCHAR AS version,NULL::VARCHAR supersedes,roa AS value,
                scope_status AS scope,'ttm_mean_corresponding_closes' AS basis,'decimal' AS unit,'CNY' AS currency,true complete
                FROM native_roa UNION ALL SELECT security_id,last_day(make_date(left(report_period,4)::INT,3*right(report_period,1)::INT,1)),
                disclosure_date::DATE,'issuer_filing',json_extract_string(source,'$.fact_id'),
                json_extract_string(source,'$.supersedes_fact_id'),value,json_extract_string(source,'$.scope'),
                json_extract_string(source,'$.ratio_basis'),json_extract_string(source,'$.ratio_unit'),json_extract_string(source,'$.currency'),
                status='valid' AND json_extract_string(source,'$.value_form')='published_complete_ratio'
                FROM journal WHERE lower(field) IN ('roa_ttm','return_on_assets_ttm','consolidated_roa_ttm')""")
            raw=con.sql("""SELECT * FROM published_ratios WHERE public_day IS NOT NULL AND complete AND scope='consolidated'
                AND basis='ttm_mean_corresponding_closes' AND unit='decimal' AND currency='CNY'""").df()
            resolved=[]
            if not raw.empty:
                for (sid,period),block in raw.groupby(['security_id','period']):
                    records=block.to_dict('records')
                    for stamp in sorted(set(block.public_day)):
                        hit=public_roa_pair(records,stamp+pd.Timedelta(days=1))
                        if hit:
                            value,route,a,b=hit
                            resolved.append((sid,period,stamp,value,route,a['source'],a['value'],b['source'] if b else None,b['value'] if b else None))
                        else:
                            resolved.append((sid,period,stamp,None,'no_unique_published_pair',None,None,None,None))
            con.execute("""CREATE TEMP TABLE pairs(security_id VARCHAR,period DATE,pub DATE,value DOUBLE,route VARCHAR,
                source_a VARCHAR,value_a DOUBLE,source_b VARCHAR,value_b DOUBLE)""")
            if resolved:
                con.executemany('INSERT INTO pairs VALUES (?,?,?,?,?,?,?,?,?)',resolved)
            paths={k:out/(k+'.parquet') for k in ('periods','components','roa_pairs','roa_inventory','roa_observations')}
            save(con,"""SELECT *,coalesce(parent_standard,parent_four) AS parent_ttm,coalesce(net_standard,net_four) AS net_ttm,
                CASE WHEN parent_standard IS NOT NULL THEN 'cumulative' WHEN parent_four IS NOT NULL THEN 'four_quarters' END parent_route,
                CASE WHEN net_standard IS NOT NULL THEN 'cumulative' WHEN net_four IS NOT NULL THEN 'four_quarters' END net_route,
                CASE WHEN equity>0 AND equity_py>0 THEN 2*coalesce(parent_standard,parent_four)/(equity+equity_py) END roe,
                CASE WHEN assets>0 AND assets_py>0 THEN 2*coalesce(net_standard,net_four)/(assets+assets_py) END roa,
                (income-income_py)/nullif(abs(income_py),0) growth,
                CASE WHEN assets>0 AND liabilities>=0 THEN liabilities/assets END leverage,
                ocf/nullif(abs(net0),0) cash_ratio FROM curves ORDER BY security_id,period,tick""",paths['periods'])
            save(con,'FROM components ORDER BY security_id,period,tick,role',paths['components'])
            save(con,'FROM pairs ORDER BY security_id,period,pub',paths['roa_pairs'])
            save(con,'FROM published_ratios ORDER BY security_id,period,source,public_day',paths['roa_observations'])
            save(con,"""SELECT source,count(*) AS rows,count_if(public_day IS NOT NULL AND complete AND scope='consolidated'
                AND basis='ttm_mean_corresponding_closes' AND unit='decimal' AND currency='CNY') qualified
                FROM published_ratios GROUP BY source ORDER BY source""",paths['roa_inventory'])
            checks=con.sql("""SELECT count_if(parent_standard<>parent_four),count_if(net_standard<>net_four),
                count_if(max_component_pub>=tick OR disclosed>=tick OR tick>period+250) FROM curves""").fetchall()[0]
            if any(checks):
                raise ValueError(('TTM chain or disclosure error',checks))
            return paths,dict(period_states=con.sql('SELECT count(*) FROM curves').fetchall()[0][0],
                              complete_roa_pairs=sum(row[4]=='two_published_roas' for row in resolved),
                              four_quarter_disagreements=checks[0]+checks[1])
    with exclusive_file_lock(settings.state/'ml-finance-v4-periods.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
