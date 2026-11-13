"""独立回读 V6/V7 月分区及原始金额，导出无逐股记录的覆盖汇总。"""
from collections import Counter
import csv
from io import StringIO
import json
from pathlib import Path

import duckdb

from .config import PROJECT_ROOT
from .csmar_financial import read
from .ml_coverage_queue import V4,V5,V6,bind_ref
from .ml_coverage_panel import GROUPS
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_plan import TTM_FACTORS
from .ml_profit_release import aggregate
from .replay_inputs import FrozenReader
from .style_cap_panel import PINS as CAP
from .style_coverage_sources import TERMS,bind
from .style_panel import KEY


def require_zero(c,query,what):
    failed=c.sql(query).fetchall()[0][0]
    if failed:
        raise ValueError(f'{what}: {failed}')


def check_sources(c,r,pins):
    ev=r.json(pins['evidence'])
    bind_ref(c,r,'proofs',ev['outputs']['proofs'])
    require_zero(c,"""SELECT count(*) FROM (SELECT *,lead(pub) OVER(PARTITION BY security_id,part,term ORDER BY pub) next_pub
        FROM proofs) WHERE amt IS NULL OR pub<part OR last_signal_day<=pub OR nullif(member,'') IS NULL
        OR (next_pub IS NOT NULL AND (last_signal_day IS NULL OR last_signal_day>next_pub))""",'invalid evidence interval')
    h=r.json(read(V4)['history'])
    catalog=r.json(h['dependencies']['catalog'])
    wide=r.json(catalog['dependencies']['wide'])
    from .ml_profit_evidence import checked_fields
    fields=r.json(catalog['outputs']['fields'])
    checked_fields(fields)
    dictionary={x['id']:x for x in fields}
    movement=dictionary['csmar.FN_FN046.SubjectCode']['source_definitions']
    definition=next(iter(movement.values()))['definition']
    if (len(movement)!=1 or '11-归属于母公司所有者权益' not in definition or '15-所有者权益合计' not in definition
            or dictionary['csmar.FN_FN046.Fn04607']['name']!='净利润'
            or dictionary['csmar.FN_FN046.Fn04643']['name']!='期末余额'):
        raise ValueError('unverified financial-statement line mapping')
    for t in {v[1] for v in TERMS.values()}:
        bind(c,t,[r.file(p['parquet']) for p in wide['parts'][t].values()])
    bind_ref(c,r,'dates',h['outputs']['dates'])
    for term,(_,table,field) in TERMS.items():
        require_zero(c,f"""SELECT count(*) FROM proofs p LEFT JOIN {table} a ON p.member=a.src_member AND p.locator=a.src_start::VARCHAR
            AND a.Stkcd=left(p.security_id,6) AND a.Accper::DATE=p.part AND a.Typrep='A'
            LEFT JOIN dates d ON d.symbol=a.Stkcd AND d.period=p.part WHERE p.term='{term}' AND p.route IN
            ('dated_clean_statement','dated_statement_at_first_disclosure','original_indirect_net_profit','original_equity_movement',
             'original_with_itemized_other_corrections','dated_comparative_republication') AND
            (a.src_member IS NULL OR d.pub IS NULL OR p.amt IS DISTINCT FROM a.{field}::DECIMAL(30,2)
             OR (p.route<>'dated_comparative_republication' AND d.pub<>p.pub) OR p.pub<d.pub
             OR (p.route='dated_statement_at_first_disclosure' AND a.DeclareDate<>d.pub::VARCHAR))""",'original CSMAR '+term)
    bind_ref(c,r,'book_source',r.json(read(CAP)['sources'])['outputs']['statements'])
    require_zero(c,"""SELECT count(*) FROM proofs p LEFT JOIN book_source b ON b.a_member=p.member AND b.a_offset::VARCHAR=p.locator
        AND b.disclosed=p.pub AND b.period=p.part AND b.symbol=left(p.security_id,6)
        WHERE p.term='ordinary_book' AND (b.symbol IS NULL OR NOT b.a_clean OR p.amt IS DISTINCT FROM b.displayed_ordinary
        OR abs(p.amt-(b.parent-coalesce(b.instruments,0)))>=0.005)""",'ordinary shareholder equity')
    from .style_cap_financial import COMMON
    ordinary='+'.join(('-' if name=='treasury' else '')+f'coalesce(a.{code}::DECIMAL(30,2),0)' for code,name in COMMON.items())
    require_zero(c,f"""SELECT count(*) FROM proofs p LEFT JOIN FS_Combas a ON a.Stkcd=left(p.security_id,6)
        AND a.Accper::DATE=p.part AND a.src_start::VARCHAR=p.locator AND a.src_member=p.member AND a.Typrep='A'
        WHERE p.term='ordinary_book' AND (a.src_member IS NULL OR abs(p.amt-({ordinary}))>=0.005
        OR abs(p.amt+coalesce(a.A003112000::DECIMAL(30,2),0)-a.A003100000::DECIMAL(30,2))>=0.005)""",'native ordinary-equity components')
    finance=r.json(r.json(read(V5)['evidence'])['dependencies']['financial'])
    bind(c,'supplier_original',[r.file(v['file']) for v in finance['partitions']])
    from .ml_parent_versions import correction_scope
    bind_ref(c,r,'source_events',catalog['events'])
    notices=c.sql("""SELECT DISTINCT e.AccountingSubjectCode,e.AccountingSubject,e.ReportObject,e.state_role
        FROM proofs p JOIN source_events e ON p.security_id=e.security_id AND list_contains(string_split(p.witness,'|'),e.AnnouncementID)
        WHERE p.term='parent_profit' AND p.route='original_with_itemized_other_corrections'""").fetchall()
    if any(correction_scope(*line)!='other' for line in notices):
        raise ValueError('an item classified as unrelated could concern parent earnings')
    for term,(field,_,_) in TERMS.items():
        require_zero(c,f"""SELECT count(*) FROM proofs p WHERE p.term='{term}' AND p.route IN
            ('dated_clean_statement','dated_statement_at_first_disclosure','original_indirect_net_profit','original_equity_movement',
             'original_with_itemized_other_corrections','dated_comparative_republication') AND NOT EXISTS (
             SELECT 1 FROM supplier_original x WHERE x.security_id=p.security_id AND x.stock_code=x.security_id
             AND x.report_end::DATE=p.part AND x.announced_on::DATE=p.pub
             AND x.if_adjusted=CASE WHEN p.route='dated_comparative_republication' THEN 1 ELSE 0 END
             AND abs(x.{field}-p.amt)<0.005 AND list_contains(string_split(p.witness,'|'),x.version_id))""",'dated supplier comparison '+term)
    from .style_cap_panel import read_direct
    coll=r.json(pins['collection'])
    market=r.json(coll['market']) if coll['market'] else {'results':[]}
    read_direct(c,r,[x for x in market['results'] if x['status'] in ('EMPTY','OK')])
    bind_ref(c,r,'market_audit',ev['outputs']['market_audit'])
    require_zero(c,"""SELECT count(*) FROM market_audit m LEFT JOIN direct d ON d.stock_code=m.stock_code
        AND d.trade_date=m.signal_day WHERE m.direct_cap IS DISTINCT FROM d.direct_cap OR m.batch_id IS DISTINCT FROM d.batch_id""",'same-code market-cap retry')
    for item in coll['documents']+r.json(pins['basis'])['documents']:
        if item.get('document'):
            r.file(item['document'])
    printed=r.json(pins['cells'])['rows']
    printed_map={(x['document_sha256'],x['pdf_page'],x['field'],x['report_period'],x['disclosure_date']):x for x in printed}
    for sid,part,term,day,amt,doc,page in c.sql("""SELECT security_id,part,term,pub,amt,member,locator
            FROM proofs WHERE route LIKE 'targeted_filing_%'""").fetchall():
        k=(doc,int(page),TERMS[term][0],f'{part.year}q{part.month//3}',str(day))
        x=printed_map[k]
        if x['stock_code']!=sid or abs(float(amt)-float(x['amount_cny']))>=0.005 or (x.get('prior_basis') and x['prior_basis'][0]>=str(day)):
            raise ValueError('printed amount, issuer or accounting-basis date mismatch')
    return {k:v for k,v in ev['statistics'].items() if k!='seconds'}


def verify(settings,pins):
    r=FrozenReader(settings)
    panel,old_panel,original=[r.json(x) for x in (pins['panel'],read(V6)['panel'],read(V4)['panel'])]
    if panel['dependencies']['previous']!=read(V6)['panel'] or panel['dependencies']['evidence']!=pins['evidence'] or list(panel['months'])!=list(old_panel['months']):
        raise ValueError('changed baseline or evidence')
    counts=Counter(); reasons=Counter(); daily=Counter(); sector=Counter(); applied=Counter()
    with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as c:
        source_check=check_sources(c,r,pins)
        for month,ref in panel['months'].items():
            part=r.json(ref)
            n=part['outputs']; o=r.json(old_panel['months'][month])['outputs']
            for name,fref in [('o',o['model_features']),('n',n['model_features']),('i',n['financial_inputs']),
                              ('parent7',n['parent_amounts']),('parent6',o['parent_amounts']),('b',n['ttm_fallbacks']),('back6',o['ttm_fallbacks'])]:
                c.read_parquet(str(r.file(fref)),file_row_number=True).create_view(name,replace=True)
            for name,fref in [('delta',n['delta']),('used',n['component_use']),('reasons',n['reasons']),
                              ('audit',r.json(original['months'][month])['outputs']['audit'])]:
                bind_ref(c,r,name,fref)
            c.execute('CREATE OR REPLACE TEMP VIEW joined AS SELECT o.file_row_number ord,'+
                ','.join('o.'+k+' AS old_'+k+',n.'+k+' AS new_'+k for k in (*KEY.split(','),'price_volume_valid','loss_flag',*FEATURE_NAMES.values()))+
                ' FROM o FULL JOIN n USING(file_row_number)')
            keycheck=' OR '.join('old_'+k+' IS DISTINCT FROM new_'+k for k in (*KEY.split(','),'price_volume_valid'))
            checks=[f'(old_{v} IS NOT NULL AND old_{v} IS DISTINCT FROM new_{v}) OR (new_{v} IS NOT NULL AND NOT isfinite(new_{v}))'
                    for v in FEATURE_NAMES.values()]
            require_zero(c,'SELECT count(*) FROM joined WHERE old_security_id IS NULL OR new_security_id IS NULL OR '+keycheck+' OR '+
                         ' OR '.join(checks)+' OR (old_loss_flag IS NOT NULL AND old_loss_flag IS DISTINCT FROM new_loss_flag)','keys, old values or order '+month)
            measured=c.sql('SELECT count(*),count(DISTINCT(security_id,trade_date)),count_if(price_volume_valid) FROM n').fetchall()[0]
            if measured!=(part['statistics']['rows'],part['statistics']['rows'],part['statistics']['price_volume']):
                raise ValueError('population mismatch '+month)
            counts['all']+=measured[0];counts['price_volume']+=measured[2] or 0
            for name in ('i','parent7','b'):
                require_zero(c,f"""SELECT count(*) FROM n FULL JOIN {name} z USING(file_row_number)
                    WHERE n.security_id IS DISTINCT FROM z.security_id OR n.stock_code IS DISTINCT FROM z.stock_code
                    OR n.trade_date IS DISTINCT FROM z.trade_date""",'shared and fallback alignment '+name)
            require_zero(c,"""SELECT count(*) FROM used u JOIN n ON n.file_row_number=u.ord LEFT JOIN proofs p
                ON (u.security_id,u.part,u.term,u.pub,u.route)=(p.security_id,p.part,p.term,p.pub,p.route)
                WHERE p.amt IS NULL OR u.security_id<>n.security_id OR u.pub>=n.trade_date::DATE
                OR n.trade_date::DATE>p.last_signal_day""",'field cutoff or source')
            for route,n_rows in c.sql('SELECT route,count(*) FROM used GROUP BY 1').fetchall(): applied[route]+=n_rows
            for family in ('parent','net'):
                expected=f'CASE WHEN month(report_period)=12 THEN {family}0 ELSE {family}0+{family}_fy-{family}4 END'
                require_zero(c,f"""SELECT count(*) FROM delta WHERE inherited_{family}_ttm IS NULL AND {family}_final IS NOT NULL
                    AND (({expected}) IS NULL OR abs({family}_final-({expected}))>=0.005)""",'current TTM components '+family)
            require_zero(c,"""SELECT count(*) FROM delta d JOIN n ON n.file_row_number=d.ord WHERE
                d.security_id<>n.security_id OR ((d.ep IS NOT NULL OR d.bp IS NOT NULL OR d.parent_roe_ttm IS NOT NULL
                OR d.roa_ttm IS NOT NULL OR d.cash_profit IS NOT NULL OR d.leverage IS NOT NULL OR d.revenue_yoy IS NOT NULL)
                AND (d.report_period IS NULL OR d.first_disclosure IS NULL OR d.first_disclosure>=d.trade_date::DATE
                OR d.trade_date::DATE-d.report_period NOT BETWEEN 0 AND 250))""",'main disclosure or age')
            formulas={'size':'ln(cap)','bp':'book/cap','ep':'parent_final/cap','roa_ttm':'net_final/((assets+assets_py)/2)',
                      'parent_roe_ttm':'parent_final/((equity+equity_py)/2)','revenue_yoy':'(income-income_py)/abs(income_py)',
                      'cash_profit':'ocf/abs(cash_net)','leverage':'liabilities/assets'}
            for f,expr in formulas.items():
                col=FEATURE_NAMES[f]
                require_zero(c,f"""SELECT count(*) FROM joined j LEFT JOIN delta d USING(ord) WHERE
                    CASE WHEN j.old_{col} IS NULL AND j.new_{col} IS NOT NULL THEN
                     d.{f} IS DISTINCT FROM j.new_{col} OR ({expr}) IS NULL OR abs(d.{f}-({expr}))>1e-10*greatest(1,abs(d.{f}))
                     ELSE d.{f} IS NOT NULL END""",'added formula '+f)
            require_zero(c,"""SELECT count(*) FROM delta WHERE (bp IS NOT NULL OR ep IS NOT NULL OR size IS NOT NULL) AND cap<=0
                OR parent_roe_ttm IS NOT NULL AND (equity<=0 OR equity_py<=0)
                OR roa_ttm IS NOT NULL AND (assets<=0 OR assets_py<=0) OR cash_profit IS NOT NULL AND cash_net=0
                OR leverage IS NOT NULL AND (assets<=0 OR liabilities<0) OR revenue_yoy IS NOT NULL AND income_py=0""",'formula domains')
            require_zero(c,"""SELECT count(*) FROM parent7 p JOIN parent6 o USING(file_row_number) JOIN i USING(file_row_number)
                WHERE p.parent_profit_ttm_cny IS DISTINCT FROM i.parent_profit_ttm_cny OR
                o.parent_profit_ttm_cny IS NOT NULL AND o.parent_profit_ttm_cny IS DISTINCT FROM p.parent_profit_ttm_cny""",'shared parent')
            for f in TTM_FACTORS:
                col=FEATURE_NAMES[f]
                require_zero(c,f"""SELECT count(*) FROM n JOIN b USING(file_row_number) JOIN back6 z USING(file_row_number)
                    WHERE b.{f}_with_fallback IS DISTINCT FROM coalesce(n.{col},z.{f}_back_value) OR
                    b.{f}_back_period IS DISTINCT FROM CASE WHEN n.{col} IS NULL THEN z.{f}_back_period END""",'earlier TTM '+f)
            for row in c.sql("""SELECT a.kind,count(*) FROM n JOIN audit a USING(security_id,stock_code,trade_date)
                    WHERE n.price_volume_valid AND n.revenue_yoy IS NULL AND a.kind NOT IN ('general_only','unknown') GROUP BY 1""").fetchall():
                sector[row[0]]+=row[1]
            for pool,test in [('all','true'),('price_volume','new_price_volume_valid')]:
                stats={v['factor']:v for v in part['statistics']['coverage'] if v['pool']==pool}
                expr=[]
                for f,names in GROUPS.items():
                    for prefix in ('old_','new_'):
                        expr.append('count_if('+' AND '.join(prefix+FEATURE_NAMES[x]+' IS NOT NULL' for x in names)+')')
                nums=c.sql('SELECT '+','.join(expr)+' FROM joined WHERE '+test).fetchall()[0]
                lost={f:0 for f in FEATURE_NAMES}
                for fac,reason,num in c.sql('SELECT factor,why,'+('n' if pool=='all' else 'eligible')+' FROM reasons').fetchall():
                    reasons[pool,fac,reason]+=num or 0
                    lost[fac]+=num or 0
                for j,(f,names) in enumerate(GROUPS.items()):
                    row=stats[f];before,after=[x or 0 for x in nums[2*j:2*j+2]]
                    if (row['before'],row['after'],row['added'])!=(before,after,after-before) or f in lost and lost[f]!=row['denominator']-after:
                        raise ValueError('monthly coverage and residuals do not reconcile '+month+' '+f)
            names=list(GROUPS)
            rows=c.sql('SELECT '+','.join(f'count_if(cnt{i}>=100)' for i in range(len(names)))+' FROM (SELECT trade_date,'+
                ','.join('count_if('+' AND '.join(FEATURE_NAMES[x]+' IS NOT NULL' for x in GROUPS[f])+f') cnt{i}' for i,f in enumerate(names))+
                ' FROM n WHERE price_volume_valid GROUP BY trade_date)').fetchall()[0]
            for f,k in zip(names,rows): daily[f]+=k or 0
    if counts!={'all':6939945,'price_volume':6566854} or len(panel['months'])!=70:
        raise ValueError('original 70-month denominator changed')
    return dict(denominators=dict(counts),months=len(panel['months']),source_checks=source_check,
                price_volume_days_at_least_100=dict(daily),unresolved_sector_revenue=dict(sector),
                component_uses=dict(applied),missing=[dict(pool=p,factor=f,reason=k,n=v) for (p,f,k),v in sorted(reasons.items())])


def export(settings,pins,directory):
    summary,monthly=aggregate(FrozenReader(settings),pins)
    verified=verify(settings,pins)
    payload=dict(version=pins['version'],panel_sha256=pins['panel']['sha256'],coverage=summary,verification=verified)
    buf=StringIO()
    writer=csv.DictWriter(buf,fieldnames=list(monthly[0]),lineterminator='\n');writer.writeheader();writer.writerows(monthly)
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    outputs={'ml_coverage_v7_summary.json':json.dumps(payload,ensure_ascii=False,indent=2,allow_nan=False,sort_keys=True)+'\n',
             'ml_coverage_v7_monthly.csv':buf.getvalue()}
    for name,body in outputs.items():
        target=directory/name
        if target.exists() and target.read_text(encoding='utf8')!=body:
            raise ValueError('existing published aggregate differs: '+name)
    for name,body in outputs.items():
        path=directory/name
        if not path.exists():
            with path.open('x',encoding='utf8',newline='') as dest:
                dest.write(body)
    return dict(months=verified['months'],coverage=len(summary),outputs=['ml_coverage_v7_summary.json','ml_coverage_v7_monthly.csv'])


def revenue_frontier(settings,pins):
    """仅算同口径上年比较列的机会。非零基数、实际公布日和版本仍待核，机会不作新增。"""
    r=FrozenReader(settings)
    months=[r.json(x)['outputs'] for x in r.json(pins['panel'])['months'].values()]
    with duckdb.connect(config={'threads':2,'memory_limit':'1300MB'}) as c:
        for name,key in [('n','model_features'),('i','financial_inputs')]:
            bind(c,name,[r.file(m[key]) for m in months])
        bind_ref(c,r,'lookup',r.json(read(V4)['history'])['outputs']['lookup_audit'])
        others=' AND '.join('n.'+v+' IS NOT NULL' for k,v in FEATURE_NAMES.items() if k!='revenue_yoy')
        values=c.sql(f"""WITH t AS (SELECT i.security_id,i.report_period,{others} only_growth,l.raw_present
            FROM i JOIN n USING({KEY}) LEFT JOIN lookup l ON l.security_id=i.security_id AND l.term='revenue'
            AND l.part=last_day(i.report_period-INTERVAL '1 year')::DATE WHERE n.price_volume_valid AND n.revenue_yoy IS NULL
            AND i.revenue_ytd_cny IS NOT NULL AND i.prior_revenue_ytd_cny IS NULL) SELECT count(*),
            count(DISTINCT(security_id,report_period)),count_if(only_growth),count_if(raw_present=false),
            count(DISTINCT(security_id,report_period)) FILTER(WHERE raw_present=false) FROM t""").fetchall()[0]
    return dict(zip(('candidate_days','carrier_periods','eight_if_only_growth','no_unique_native_days','no_unique_native_carriers'),values))


def card(settings,pins,symbol,day):
    r=FrozenReader(settings)
    panel=r.json(pins['panel'])
    month=day.strftime('%Y-%m')
    if month not in panel['months']:
        raise ValueError('date outside the frozen release')
    out=r.json(panel['months'][month])['outputs']
    with duckdb.connect() as c:
        c.read_parquet(str(r.file(out['model_features'])),file_row_number=True).create_view('panel')
        bind_ref(c,r,'uses',out['component_use'])
        bind_ref(c,r,'proofs',r.json(pins['evidence'])['outputs']['proofs'])
        def records(query):
            cursor=c.execute(query,[symbol,day])
            names=[col[0] for col in cursor.description]
            return [dict(zip(names,row)) for row in cursor.fetchall()]
        return dict(features=records('SELECT * EXCLUDE(file_row_number) FROM panel WHERE stock_code=? AND trade_date::DATE=?'),
            supplementary_cells=records("""SELECT u.role,u.part,p.pub,p.last_signal_day,p.amt,p.route,p.member,p.locator,p.witness
                FROM panel n JOIN uses u ON n.file_row_number=u.ord JOIN proofs p
                ON (p.security_id,p.part,p.term,p.pub,p.route)=(u.security_id,u.part,u.term,u.pub,u.route)
                WHERE n.stock_code=? AND n.trade_date::DATE=? ORDER BY u.role"""))
