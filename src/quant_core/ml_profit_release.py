"""用冻结原表、已发布分区和独立公式复核 V5；公开导出仅包含聚合数。"""
from collections import Counter
import csv
from io import StringIO
import json
from math import isclose
from pathlib import Path

import duckdb

from .csmar_financial import read
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_plan import PINS as V4, TTM_FACTORS
from .ml_profit_priority import selected
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY


def aggregate(r,release):
    panel = r.json(release['panel'])
    counts = Counter()
    monthly = []
    for month,ref in panel['months'].items():
        for row in r.json(ref)['statistics']['coverage']:
            d = {'month':month,**row}
            d['exited'] = 0
            d['before_pct'] = round(100*d['before']/d['denominator'],6) if d['denominator'] else None
            d['after_pct'] = round(100*d['after']/d['denominator'],6) if d['denominator'] else None
            monthly.append(d)
            for col in ('before','after','added','exited','denominator'):
                counts[d['pool'],d['factor'],col] += d[col]
    summary = []
    for pool,factor in sorted({key[:2] for key in counts}):
        row = dict(pool=pool,factor=factor)
        row.update({k:counts[pool,factor,k] for k in ('denominator','before','after','added','exited')})
        for k in ('before','after'):
            row[k+'_pct'] = round(100*row[k]/row['denominator'],6)
        row['gain_pp'] = round(100*(row['after']-row['before'])/row['denominator'],6)
        summary.append(row)
    return summary,monthly


def original_controls(con,r,base,panel,release):
    hist = r.json(base['history'])
    wide = r.json(r.json(hist['dependencies']['catalog'])['dependencies']['wide'])
    for n in ('FS_Comins','FS_Comscfi','FS_Combas'):
        bind(con,n,[r.file(v['parquet']) for v in wide['parts'][n].values()])
    bind(con,'proofs',[r.file(r.json(release['evidence'])['outputs']['proofs'])])
    counts = con.sql("""SELECT count(*),count_if(i.Stkcd IS NULL OR c.Stkcd IS NULL OR
        p.amt IS DISTINCT FROM try_cast(i.B002000000 AS DECIMAL(30,2)) OR
        p.amt IS DISTINCT FROM try_cast(c.D000101000 AS DECIMAL(30,2)) OR
        c.IfCorrect IS DISTINCT FROM '0' OR nullif(c.DeclareDate,'') IS NOT NULL OR
        i.IfCorrect IS DISTINCT FROM '1' OR i.DeclareDate::DATE IS DISTINCT FROM p.pub OR p.term<>'profit')
        FROM proofs p LEFT JOIN FS_Comins i ON left(p.security_id,6)=i.Stkcd AND p.part=i.Accper::DATE AND i.Typrep='A'
        LEFT JOIN FS_Comscfi c ON c.Stkcd=left(p.security_id,6) AND c.Accper::DATE=p.part AND c.Typrep='A'
        WHERE p.route='clean_indirect_cashflow'""").fetchall()[0]
    if not counts[0] or counts[1]!=0:
        raise ValueError('indirect cash-flow source recheck failed')
    blocked = con.sql("""SELECT DISTINCT term,route FROM proofs WHERE security_id='688538.SH' AND part='2024-12-31'""").fetchall()
    if blocked!=[('profit','clean_indirect_cashflow')]:
        raise ValueError('unlabelled income statement crossed the ownership boundary')
    used = r.json(panel['dependencies']['states'])['outputs']['used_components']
    bind(con,'used',[r.file(used)])
    invalid = con.sql("""SELECT count(*) FROM used u WHERE NOT compatible OR old_amount IS NOT NULL OR pub>=tick
        OR NOT EXISTS (SELECT 1 FROM proofs p WHERE (u.security_id,u.part,u.term,u.pub,u.witness,u.route)=
             (p.security_id,p.part,p.term,p.pub,p.witness,p.route) AND p.amt=u.amount
             AND (p.last_signal_day IS NULL OR u.tick<=p.last_signal_day))""").fetchall()[0][0]
    if invalid:
        raise ValueError('orphan component or evidence outside its published dates')
    # 招商港口是公开原件核验例。资产、权益分别取对应季度末，正负利润不作筛选。
    lookup = con.sql("""SELECT i.Accper,i.B002000101::DECIMAL(30,2),i.B002000000::DECIMAL(30,2),
        b.A003100000::DECIMAL(30,2),b.A001000000::DECIMAL(30,2)
        FROM FS_Comins i JOIN FS_Combas b USING(Stkcd,Accper,Typrep) WHERE i.Stkcd='001872' AND i.Typrep='A'
        AND i.Accper IN ('2019-09-30','2019-12-31','2020-09-30') ORDER BY i.Accper""").fetchall()
    old,fy,now = lookup
    p = now[1]+fy[1]-old[1]
    n = now[2]+fy[2]-old[2]
    bind(con,'case_delta',[r.file(r.json(panel['months']['2021-02'])['outputs']['delta'])])
    got = con.sql("""SELECT usable_cap,ep,parent_roe_ttm,roa_ttm FROM case_delta WHERE
        security_id='001872.SZ' AND trade_date='2021-02-01'""").fetchall()
    if len(got)!=1:
        raise ValueError('expected all three port-company repairs')
    cap,ep,roe,roa = got[0]
    if not all(isclose(a,b,rel_tol=1e-13) for a,b in [(ep,float(p)/cap),(roe,float(2*p/(old[3]+now[3]))),
                                                        (roa,float(2*n/(old[4]+now[4])))]):
        raise ValueError('three issuer controls differ from independently read statement rows')
    bind(con,'base_facts',[r.file(hist['outputs']['facts'])])
    for sid,period,route,term in [('000078.SZ','2019-12-31','csmar_closed_correction_chain','parent_profit'),
                                  ('600519.SH','2022-12-31','verified_restatement','profit')]:
        nversions=con.execute("""SELECT count(distinct amount) FROM base_facts WHERE security_id=? AND part=?
            AND route=? AND term=? AND amount IS NOT NULL""",[sid,period,route,term]).fetchall()[0][0]
        if nversions<2 or con.execute('SELECT count(*) FROM proofs WHERE security_id=? AND part=? AND term=?',
                                      [sid,period,term]).fetchall()[0][0]:
            raise ValueError('known distinct profit versions lost their protection')
    bind(con,'alloy',[r.file(r.json(panel['months']['2025-11'])['outputs']['model_features'])])
    before,after = con.sql("""SELECT parent_roe_ttm,consolidated_roa_ttm FROM alloy WHERE security_id='300697.SZ'
        AND trade_date IN ('2025-11-20','2025-11-21') ORDER BY trade_date""").fetchall()
    if before[0]!=after[0] or not 0<before[1]<after[1]:
        raise ValueError('documented asset adjustment date changed')
    return counts[0]


def verify(settings,release):
    r = FrozenReader(settings)
    base = read(V4)
    panel = r.json(release['panel'])
    old = r.json(base['panel'])
    if panel['dependencies']['previous']!=base['panel'] or list(panel['months'])!=list(old['months']) or len(old['months'])!=70:
        raise ValueError('different frozen universe')
    docs = r.json(release['documents'])
    if r.json(release['remaining'])['dependencies']['current_panel']!=release['panel']:
        raise ValueError('remaining priority uses a different panel')
    expected = [(sid,day.isoformat()) for sid,_,day in selected(settings,release['priority'])]
    if expected!=[(d['symbol'],d['announced_on']) for d in docs['documents'][:len(expected)]]:
        raise ValueError('downloaded batch differs from the preselected reports')
    for d in docs['documents']:
        if 'document' in d:
            r.file(d['document'])
    if r.json(release['filings'])['dependencies']['documents']!=release['documents']:
        raise ValueError('filing receipts differ')
    verified = Counter()
    routes = Counter()
    daily100 = Counter()
    with duckdb.connect(config={'threads':3,'memory_limit':'1600MB'}) as con:
        verified['indirect_source_rows'] = original_controls(con,r,base,panel,release)
        for m,ref in panel['months'].items():
            v = r.json(ref);a = v['outputs'];o = r.json(old['months'][m])['outputs']
            if v['dependencies']['parent']!=old['months'][m]:
                raise ValueError('incorrect parent month '+m)
            for n,ref in [('new',a['model_features']),('old',o['model_features'])]:
                con.read_parquet(str(r.file(ref)),file_row_number=True).create_view(n,replace=True)
            for n,ref in [('delta',a['delta']),('audit',o['audit']),('back',a['ttm_fallbacks']),('oldback',o['ttm_fallbacks'])]:
                bind(con,n,[r.file(ref)])
            checks = []
            for field in con.table('old').columns:
                src = 'o.'+field
                for k in TTM_FACTORS:
                    if field==FEATURE_NAMES[k]:
                        src = f'coalesce({src},d.{k})'
                        checks.extend([f'(d.{k} IS NOT NULL AND o.{field} IS NOT NULL)',
                                       f'(d.{k} IS NOT NULL AND NOT isfinite(d.{k}))'])
                checks.append('n.'+field+' IS DISTINCT FROM '+src)
            join = f'FROM new n FULL JOIN old o USING(file_row_number) LEFT JOIN delta d ON '+ ' AND '.join(
                f'n.{k}=d.{k}' for k in KEY.split(','))
            if con.sql('SELECT count(*) '+join+' WHERE '+' OR '.join(checks)).fetchall()[0][0]:
                raise ValueError('old value, order or new value differs in '+m)
            if con.sql(f"""SELECT count(*) FROM delta d LEFT JOIN audit a USING({KEY}) WHERE
                a.security_id IS NULL OR NOT a.read_current OR NOT a.on_time OR a.kind<>'general_only' OR
                d.report_period<>a.report_period OR a.signal_day-a.report_period NOT BETWEEN 0 AND 250 OR
                a.first_disclosure>=a.signal_day OR d.tick>a.signal_day OR
                (d.ep IS NOT NULL AND (a.ep IS NOT NULL OR d.parent_cny IS NULL OR a.usable_cap<=0 OR
                 d.ep IS DISTINCT FROM d.parent_cny/a.usable_cap)) OR
                (d.parent_roe_ttm IS NOT NULL AND (least(d.eq_end,d.eq_prior)<=0 OR d.eq_end IS NULL OR d.eq_prior IS NULL OR
                 d.parent_roe_ttm IS DISTINCT FROM 2*d.parent_cny/(d.eq_end+d.eq_prior))) OR
                (d.roa_ttm IS NOT NULL AND (least(d.asset_end,d.asset_prior)<=0 OR d.asset_end IS NULL OR d.asset_prior IS NULL OR
                 d.roa_ttm IS DISTINCT FROM 2*d.net_cny/(d.asset_end+d.asset_prior)))""").fetchall()[0][0]:
                raise ValueError('financial formula or decision date: '+m)
            fall = []
            for f in TTM_FACTORS:
                col = FEATURE_NAMES[f]
                for b in con.table('back').columns:
                    if b==f+'_with_fallback':
                        fall.append(f'b.{b} IS DISTINCT FROM coalesce(n.{col},p.{f}_back_value)')
                    elif b.startswith(f+'_'):
                        fall.append(f'b.{b} IS DISTINCT FROM CASE WHEN n.{col} IS NULL THEN p.{b} END')
            if con.sql(f'SELECT count(*) FROM new n FULL JOIN back b USING({KEY}) FULL JOIN oldback p USING({KEY}) WHERE '
                       +' OR '.join(['n.security_id IS NULL','b.security_id IS NULL','p.security_id IS NULL',*fall])).fetchall()[0][0]:
                raise ValueError('fallback crossed current-period repair: '+m)
            totals = con.sql('SELECT count(*),count(DISTINCT(security_id,stock_code,trade_date)),count_if(price_volume_valid) FROM new').fetchall()[0]
            if totals[0]!=totals[1] or totals[0]!=v['statistics']['rows'] or totals[2]!=v['statistics']['price_volume']:
                raise ValueError('population: '+m)
            verified['candidate_days']+=totals[0]
            verified['price_volume_days']+=totals[2]
            denominators = {row['pool']:row['denominator'] for row in v['statistics']['coverage']}
            for pool,where in [('all','true'),('price_volume','o.price_volume_valid')]:
                sets = {k:[val] for k,val in FEATURE_NAMES.items()}
                sets.update(valuation=[FEATURE_NAMES[f] for f in ('size','bp','ep')],all_eight=list(FEATURE_NAMES.values()))
                metrics = [f"count_if({' AND '.join(f'{pref}.{field} IS NOT NULL' for field in fs)})"
                           for fs in sets.values() for pref in ('o','n')]
                nums = con.sql(f"SELECT {','.join(metrics)} FROM old o JOIN new n USING(file_row_number) WHERE {where}").fetchall()[0]
                measured = {k:tuple(int(n or 0) for n in nums[2*i:2*i+2]) for i,k in enumerate(sets)}
                for row in v['statistics']['coverage']:
                    if row['pool']==pool and measured[row['factor']]!=(row['before'],row['after']):
                        raise ValueError(('published coverage disagrees',m,pool,row['factor'],measured[row['factor']],
                                          row['before'],row['after']))
                if denominators[pool]!=(totals[0] if pool=='all' else totals[2]):
                    raise ValueError('coverage denominator disagrees: '+m)
            for proof,n in con.sql(f"""SELECT coalesce(d.net_proof,'endpoint_only'),count(*) FROM delta d JOIN new n USING({KEY})
                  WHERE n.price_volume_valid AND d.roa_ttm IS NOT NULL GROUP BY 1""").fetchall():
                routes[proof] += n
            cols = [(k,pref,FEATURE_NAMES[k]) for k in TTM_FACTORS for pref in ('o','n')]
            daily = ','.join(f'count_if({pref}.{col} IS NOT NULL) AS {pref}_{k}' for k,pref,col in cols)
            totals100 = ','.join(f'count_if({pref}_{k}>=100)' for k,pref,_ in cols)
            ds = con.sql(f"""SELECT {totals100} FROM (SELECT o.trade_date,{daily} FROM old o JOIN new n USING(file_row_number)
                WHERE o.price_volume_valid GROUP BY o.trade_date) counts""").fetchall()[0]
            for (k,pref,_),val in zip(cols,ds):
                daily100[k,pref] += int(val or 0)
        if (verified['candidate_days'],verified['price_volume_days'])!=(6939945,6566854):
            raise ValueError('frozen denominator changed')
    return dict(months=70,**verified,price_volume_new_roa_by_profit_witness=dict(routes),
                price_volume_days100={k:{'v4':daily100[k,'o'],'v5':daily100[k,'n']} for k in TTM_FACTORS})


def export(r,release,folder):
    summary,monthly = aggregate(r,release)
    buf = StringIO(newline='')
    writer = csv.DictWriter(buf,fieldnames=list(monthly[0]),lineterminator='\n')
    writer.writeheader()
    writer.writerows(monthly)
    payload = {'version':release['version'],'panel_sha256':release['panel']['sha256'],'coverage':summary}
    for name,body in [('ml_profit_v5_monthly.csv',buf.getvalue()),('ml_profit_v5_summary.json',
                      json.dumps(payload,indent=2,ensure_ascii=False,allow_nan=False)+'\n')]:
        dest = Path(folder)/name
        if dest.exists():
            if dest.read_bytes()!=body.encode('utf8'):
                raise ValueError('different existing aggregate '+name)
        else:
            with dest.open('x',encoding='utf8',newline='') as f:
                f.write(body)
