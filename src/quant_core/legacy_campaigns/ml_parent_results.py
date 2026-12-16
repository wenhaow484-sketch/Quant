"""用冻结分母、原生归母字段及三段利润组成项复核 V6；对外只导出聚合结果。"""
from collections import Counter
import csv
from decimal import Decimal
import json
from pathlib import Path

import duckdb

from ..csmar_financial import read
from ..ml_finance_panel import FEATURE_NAMES
from ..ml_finance_plan import PINS as V4
from ..ml_parent_panel import EP,ROE
from ..ml_parent_review import V5
from ..ml_profit_release import aggregate
from ..infra.publication import FrozenReader
from ..style_coverage_sources import bind
from ..style_panel import KEY


def global_checks(c,r,release,panel):
    base=read(V4)
    prev=read(V5)
    version=r.json(release['versions'])
    hist=r.json(base['history'])
    wide=r.json(r.json(hist['dependencies']['catalog'])['dependencies']['wide'])
    bind(c,'native_income',[r.file(p['parquet']) for p in wide['parts']['FS_Comins'].values()])
    for tbl,ref in [('dates',hist['outputs']['dates']),('proofs',version['outputs']['proofs']),
                    ('assessment',version['outputs']['assessment']),('v4pieces',r.json(base['periods'])['outputs']['components']),
                    ('priority',r.json(prev['remaining'])['outputs']['priority'])]:
        bind(c,tbl,[r.file(ref)])
    if c.sql("""SELECT count(*) FROM assessment a FULL JOIN (FROM priority WHERE ep>0 OR roe>0) q
        USING(security_id,part) WHERE a.security_id IS NULL OR q.security_id IS NULL OR
        a.ep_opportunity<>q.ep OR a.roe_opportunity<>q.roe""").fetchall()[0][0]:
        raise ValueError('some V5 single-missing parent keys were not assessed')
    split=[x for x in r.json(release['reviews'])['rows'] if x['status']=='parent_split']
    c.execute('CREATE TEMP TABLE resolved_scope(security_id VARCHAR,part DATE,pub DATE,parent DECIMAL(30,2),ordinary DECIMAL(30,2))')
    if split:
        c.executemany('INSERT INTO resolved_scope VALUES (?,?,?,?,?)',
            [(x['security_id'],x['part'],x['pub'],x['amounts']['parent'],x['amounts']['ordinary']) for x in split])
    n=c.sql("""SELECT count(*) FROM proofs p LEFT JOIN native_income s ON left(p.security_id,6)=s.Stkcd AND
        p.part=s.Accper::DATE AND s.Typrep='A' LEFT JOIN dates d ON d.symbol=s.Stkcd AND d.period=p.part
        WHERE s.Stkcd IS NULL OR s.IfCorrect<>'1' OR d.pub IS NULL OR d.pub>p.pub OR s.DeclareDate::DATE<>d.pub
        OR p.raw_csmar IS DISTINCT FROM s.B002000101::DECIMAL(30,2) OR (p.amt IS DISTINCT FROM p.raw_csmar AND
        NOT EXISTS (SELECT 1 FROM resolved_scope x WHERE (x.security_id,x.part,x.parent,x.ordinary)=
        (p.security_id,p.part,p.amt,p.raw_csmar) AND x.pub<=p.pub AND p.panda_version IS NOT NULL))
        OR (p.last_signal_day IS NOT NULL AND p.last_signal_day<=p.pub)
        OR p.term<>'parent_profit'""").fetchall()[0][0]
    if n or c.sql("""WITH r AS (SELECT *,lead(pub) OVER(PARTITION BY security_id,part ORDER BY pub) n FROM proofs)
        SELECT count(*) FROM r WHERE n IS NOT NULL AND (last_signal_day IS NULL OR last_signal_day>n OR n<=pub)""").fetchall()[0][0]:
        raise ValueError('invalid source amount, overlapping interval or publication date')
    financial=r.json(r.json(prev['evidence'])['dependencies']['financial'])
    bind(c,'panda_source',[r.file(p['file']) for p in financial['partitions']])
    if c.sql("""SELECT count(*) FROM proofs p LEFT JOIN panda_source s ON s.security_id=p.security_id
        AND s.report_end::DATE=p.part AND s.version_id=p.panda_version AND s.announced_on::DATE=p.pub
        WHERE p.route IN ('panda_parent_scope_resolved','csmar_named_periodic_filing','panda_dated_parent_republication')
        AND (s.version_id IS NULL OR s.parent_profit IS NULL OR abs(s.parent_profit-p.amt)>=0.005 OR
            (p.route='panda_dated_parent_republication' AND (s.if_adjusted<>1 OR NOT EXISTS(
                SELECT 1 FROM dates d WHERE d.symbol=left(s.security_id,6) AND d.pub=p.pub))) OR
            (p.route<>'panda_dated_parent_republication' AND s.if_adjusted<>0))""").fetchall()[0][0]:
        raise ValueError('reported PandaData version or publication clock differs')
    for item in split:
        fact=c.execute("""SELECT amt,raw_csmar FROM proofs WHERE security_id=? AND part=? AND pub=? AND
            route='panda_parent_scope_resolved'""",[item['security_id'],item['part'],item['pub']]).fetchall()
        amounts={k:Decimal(v) for k,v in item['amounts'].items()}
        if fact!=[(amounts['group']-amounts['minority'],amounts['ordinary'])] or amounts['parent']!=amounts['ordinary']+amounts['other']:
            raise ValueError('known ordinary-share and parent definitions were merged')
    states=r.json(panel['dependencies']['states'])
    bind(c,'lineage',[r.file(states['outputs']['components'])])
    bind(c,'states',[r.file(states['outputs']['states'])])
    c.execute("""CREATE TEMP TABLE ttm_check AS WITH t AS (SELECT security_id,period,base_tick,tick,
        max(amount) FILTER(WHERE role='parent0') cur,max(amount) FILTER(WHERE role='parent_fy') fy,
        max(amount) FILTER(WHERE role='parent4') cmp,max(public_day) FILTER(WHERE amount IS NOT NULL AND role LIKE 'parent%') pub
        FROM lineage GROUP BY ALL) SELECT *,CASE WHEN month(period)=12 THEN cur ELSE cur+fy-cmp END ttm FROM t""")
    if c.sql("""SELECT count(*) FROM ttm_check t JOIN states s USING(security_id,period,base_tick,tick)
        WHERE s.new_parent IS NOT NULL AND (t.ttm IS DISTINCT FROM s.new_parent OR t.pub>=t.tick)""").fetchall()[0][0]:
        raise ValueError('TTM does not match the dated original components')
    c.execute("""CREATE TEMP TABLE single_gap AS SELECT security_id,period,tick,part FROM (
        SELECT p.*,count_if(amount IS NULL) OVER(PARTITION BY security_id,period,tick) missing
        FROM v4pieces p WHERE role IN ('parent0','parent4','parent_fy') AND (month(period)<>12 OR role='parent0'))
        WHERE missing=1 AND amount IS NULL AND compatible AND route IS DISTINCT FROM 'same_day_amount_conflict'""")
    return {k:v for k,v in version['statistics'].items() if k!='seconds'}


def queue_counts(c):
    rows=c.sql(f"""WITH paired AS (
        SELECT a.signal_day,u.security_id,u.part,k.first_usable,k.initial_decision,
          (o.{EP} IS NULL AND a.usable_cap>0) ep, (o.{ROE} IS NULL AND a.eq_end>0 AND a.eq_prior>0) roe,
          n.{EP} IS NOT NULL ep_now,n.{ROE} IS NOT NULL roe_now
        FROM single_gap u JOIN audit a ON (a.security_id,a.report_period,a.h0_tick)=(u.security_id,u.period,u.tick)
        JOIN old o ON (o.security_id,o.stock_code,o.trade_date)=(a.security_id,a.stock_code,a.trade_date)
        JOIN new n ON n.file_row_number=o.file_row_number JOIN assessment k ON (u.security_id,u.part)=(k.security_id,k.part)
        WHERE a.read_current AND a.kind='general_only' AND a.price_volume_valid),
        reasoned AS (SELECT p.*,CASE WHEN first_usable IS NULL THEN initial_decision
          WHEN signal_day<first_usable THEN 'before_first_usable_version'
          WHEN NOT EXISTS(SELECT 1 FROM proofs w WHERE (w.security_id,w.part)=(p.security_id,p.part) AND w.pub<signal_day
            AND (w.last_signal_day IS NULL OR signal_day<=w.last_signal_day)) THEN 'version_expired'
          ELSE 'companion_scope_or_other_gate' END reason FROM paired p)
        SELECT reason,count_if(ep),count_if(ep AND ep_now),count_if(roe),count_if(roe AND roe_now)
        FROM reasoned GROUP BY reason""").fetchall()
    return rows


def verify(settings,release):
    r=FrozenReader(settings)
    panel=r.json(release['panel'])
    v5=read(V5)
    prev=r.json(v5['panel'])['months']
    orig=r.json(read(V4)['panel'])['months']
    version=r.json(release['versions'])
    rv=r.json(release['reviews'])
    if (panel['dependencies']['previous']!=v5['panel'] or list(prev)!=list(panel['months']) or len(prev)!=70
        or panel['dependencies']['versions']!=release['versions'] or version['dependencies']['reviews']!=release['reviews']
        or rv['documents']!=release['documents'] or version['dependencies']['queue']!=v5['remaining']):
        raise ValueError('unrelated parent release or evidence receipts')
    for item in r.json(release['documents'])['documents']:
        if item.get('document'):
            r.file(item['document'])
    total=Counter();queue=Counter();days100=Counter();remaining=Counter();by_source=Counter();shared_counts=Counter()
    network=Counter()
    for receipt in release.get('collection_passes',[release['documents']]):
        network.update(r.json(receipt)['requests'])
    with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as c:
        inventory=global_checks(c,r,release,panel)
        for m,ref in panel['months'].items():
            month=r.json(ref)
            a,o,n=r.json(orig[m])['outputs'],r.json(prev[m])['outputs'],month['outputs']
            for tbl,record in [('old',o['model_features']),('new',n['model_features']),('shared',n['parent_amounts'])]:
                c.read_parquet(str(r.file(record)),file_row_number=True).create_view(tbl,replace=True)
            for tbl,record in [('audit',a['audit']),('prev_delta',o['delta']),('delta',n['delta']),
                               ('old_fallback',o['ttm_fallbacks']),('new_fallback',n['ttm_fallbacks'])]:
                bind(c,tbl,[r.file(record)])
            equal_fields=[f'n.{f} IS DISTINCT FROM o.{f}' for f in c.table('old').columns if f not in (EP,ROE,'file_row_number')]
            eq=' AND '.join(f'n.{k}=d.{k}' for k in KEY.split(','))
            delta_checks=[]
            for col,added in [(EP,'ep'),(ROE,'roe')]:
                delta_checks.extend([f'n.{col} IS DISTINCT FROM coalesce(o.{col},d.{added})',
                                     f'(o.{col} IS NOT NULL AND d.{added} IS NOT NULL)',
                                     f'(n.{col} IS NOT NULL AND NOT isfinite(n.{col}))'])
            if c.sql(f"""SELECT count(*) FROM new n FULL JOIN old o USING(file_row_number) LEFT JOIN delta d ON {eq}
                WHERE """+' OR '.join(equal_fields+delta_checks)).fetchall()[0][0]:
                raise ValueError('V5 key, ordering or published value changed: '+m)
            if c.sql("""SELECT count(*) FROM new n FULL JOIN shared p USING(file_row_number) WHERE
                (n.security_id,n.stock_code,n.trade_date,n.price_volume_valid) IS DISTINCT FROM
                (p.security_id,p.stock_code,p.trade_date,p.price_volume_valid) OR
                (p.parent_profit_ttm_cny IS NOT NULL AND (p.first_disclosure IS NULL OR p.first_disclosure>=p.trade_date::DATE OR
                 p.trade_date::DATE-p.report_period NOT BETWEEN 0 AND 250 OR NOT isfinite(p.parent_profit_ttm_cny))) OR
                (p.recovered_numerator AND (p.evidence_tick IS NULL OR p.evidence_tick>p.trade_date))""").fetchall()[0][0]:
                raise ValueError('shared financial field has invalid timing or keys: '+m)
            if c.sql(f"""WITH z AS (SELECT n.{EP} ep,n.{ROE} roe,p.parent_profit_ttm_cny amt,a.usable_cap,
                coalesce(a.eq_end,b.eq_end,d.eq_end) e1,coalesce(a.eq_prior,b.eq_prior,d.eq_prior) e0
                FROM new n JOIN shared p USING({KEY}) JOIN audit a USING({KEY})
                LEFT JOIN prev_delta b USING({KEY}) LEFT JOIN delta d USING({KEY}))
                SELECT count(*) FROM z WHERE (ep IS NOT NULL AND (amt IS NULL OR usable_cap IS NULL OR usable_cap<=0 OR
                abs(ep-amt/usable_cap)>1e-10)) OR (roe IS NOT NULL AND (amt IS NULL OR e1 IS NULL OR e0 IS NULL OR
                least(e1,e0)<=0 OR abs(roe-2*amt/(e1+e0))>1e-9))""").fetchall()[0][0]:
                raise ValueError('EP or ROE disagrees with the shared reported parent amount: '+m)
            if c.sql("""SELECT count(*) FROM shared p LEFT JOIN ttm_check t ON
                (p.security_id,p.report_period,p.base_tick,p.evidence_tick)=(t.security_id,t.period,t.base_tick,t.tick)
                WHERE p.recovered_numerator AND (t.ttm IS NULL OR abs(t.ttm-p.parent_profit_ttm_cny)>=0.005)""").fetchall()[0][0]:
                raise ValueError('recovered amount cannot be reproduced: '+m)
            if c.sql(f"""SELECT count(*) FROM shared p LEFT JOIN delta d USING({KEY}) JOIN states s ON
                (p.security_id,p.report_period,p.base_tick,p.evidence_tick)=(s.security_id,s.period,s.base_tick,s.tick)
                WHERE p.recovered_numerator AND (p.trade_date::DATE>s.profit_block OR
                   (d.roe IS NOT NULL AND p.trade_date::DATE>s.equity_block))""").fetchall()[0][0]:
                raise ValueError('a known different comparative basis was used: '+m)
            fall=[]
            for field in c.table('new_fallback').columns:
                if field in KEY.split(','):
                    continue
                expr='b.'+field
                for key,col in [('ep',EP),('parent_roe_ttm',ROE)]:
                    if field==key+'_with_fallback':
                        expr=f'coalesce(n.{col},b.{key}_back_value)'
                    elif field.startswith(key+'_'):
                        expr=f'CASE WHEN n.{col} IS NULL THEN b.{field} END'
                fall.append(f'u.{field} IS DISTINCT FROM {expr}')
            if c.sql(f'SELECT count(*) FROM new n FULL JOIN new_fallback u USING({KEY}) FULL JOIN old_fallback b USING({KEY}) '
                     +'WHERE n.security_id IS NULL OR u.security_id IS NULL OR b.security_id IS NULL OR '+' OR '.join(fall)).fetchall()[0][0]:
                raise ValueError('earlier-period and current values mixed: '+m)
            expected=month['statistics']
            counts=c.sql('SELECT count(*),count(DISTINCT(security_id,stock_code,trade_date)),count_if(price_volume_valid) FROM new').fetchall()[0]
            if counts!=(expected['rows'],expected['rows'],expected['price_volume']):
                raise ValueError('frozen candidate denominator '+m)
            total['all']+=counts[0];total['price_volume']+=counts[2]
            groups={k:[v] for k,v in FEATURE_NAMES.items()}
            groups.update(valuation=[FEATURE_NAMES[k] for k in ('size','bp','ep')],all_eight=list(FEATURE_NAMES.values()))
            for pool,where in [('all','true'),('price_volume','n.price_volume_valid')]:
                avail=c.sql('SELECT count_if(parent_profit_ttm_cny IS NOT NULL),count_if(recovered_numerator),'
                            'count_if(parent_profit_ttm_cny<0),count_if(parent_profit_ttm_cny=0) FROM shared n WHERE '+where).fetchall()[0]
                for key,value in zip(('available','new','negative','zero'),avail):
                    shared_counts[pool,key]+=int(value or 0)
                expr=[f"count_if({' AND '.join(f'{p}.{f} IS NOT NULL' for f in cols)})" for cols in groups.values() for p in ('o','n')]
                values=c.sql(f"SELECT {','.join(expr)} FROM old o JOIN new n USING(file_row_number) WHERE {where}").fetchall()[0]
                measured={k:tuple(int(x or 0) for x in values[2*i:2*i+2]) for i,k in enumerate(groups)}
                for row in expected['coverage']:
                    if row['pool']==pool and (row['before'],row['after'])!=measured[row['factor']]:
                        raise ValueError('independent coverage check: '+m)
            for status,ep,n_ep,roe,n_roe in queue_counts(c):
                for key,before,now in [('ep',ep,n_ep),('roe',roe,n_roe)]:
                    queue[key,'before']+=int(before or 0);queue[key,'recovered']+=int(now or 0)
                    remaining[key,status]+=int(before or 0)-int(now or 0)
            for route,ep,roe in c.sql(f"""SELECT d.source,count_if(d.ep IS NOT NULL),count_if(d.roe IS NOT NULL)
                FROM delta d JOIN new n USING({KEY}) WHERE price_volume_valid GROUP BY 1""").fetchall():
                by_source['ep',route]+=int(ep or 0);by_source['roe',route]+=int(roe or 0)
            d=c.sql(f"""SELECT count_if(ep>=100),count_if(roe>=100) FROM (SELECT trade_date,
                count_if({EP} IS NOT NULL) ep,count_if({ROE} IS NOT NULL) roe FROM new WHERE price_volume_valid GROUP BY trade_date)""").fetchall()[0]
            days100['ep']+=int(d[0] or 0);days100['roe']+=int(d[1] or 0)
    if total!={'all':6939945,'price_volume':6566854} or queue['ep','before']!=530107 or queue['roe','before']!=513580:
        raise ValueError(('frozen denominators or V5 opportunities changed',total,queue))
    return dict(months=len(prev),denominators=dict(total),report_periods=inventory,price_volume_days100=dict(days100),
                network=dict(network),shared_ttm={p:{k:shared_counts[p,k] for k in ('available','new','negative','zero')}
                       for p in ('all','price_volume')},
                single_gap={k:dict(opportunity=queue[k,'before'],recovered=queue[k,'recovered'],
                                   remaining=queue[k,'before']-queue[k,'recovered']) for k in ('ep','roe')},
                residual_by_reason={k:{s:n for (f,s),n in remaining.items() if f==k and n} for k in ('ep','roe')},
                additions_by_source={k:{s:n for (f,s),n in by_source.items() if f==k and n} for k in ('ep','roe')})


def export(settings,release,folder):
    verified=verify(settings,release)
    summary,monthly=aggregate(FrozenReader(settings),release)
    from io import StringIO
    stream=StringIO(newline='')
    writer=csv.DictWriter(stream,fieldnames=list(monthly[0]),lineterminator='\n')
    writer.writeheader();writer.writerows(monthly)
    public=dict(version=release['version'],panel_sha256=release['panel']['sha256'],coverage=summary,verification=verified)
    for name,body in [('ml_parent_v6_monthly.csv',stream.getvalue()),('ml_parent_v6_summary.json',
                      json.dumps(public,indent=2,ensure_ascii=False,sort_keys=True,allow_nan=False)+'\n')]:
        path=Path(folder)/name
        if path.exists() and path.read_bytes()!=body.encode('utf8'):
            raise ValueError('existing coverage export differs: '+name)
        if not path.exists():
            with path.open('x',encoding='utf8',newline='') as f:
                f.write(body)
    return verified
