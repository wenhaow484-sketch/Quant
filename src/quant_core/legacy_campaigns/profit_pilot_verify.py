"""Compare the sparse release with the parent, recomputing every coverage count from the feature rows."""
import csv
from collections import Counter, defaultdict
import json

import duckdb

from ..config import PROJECT_ROOT
from ..ml_complete_queue import CONNECT, bind_ref, read
from ..ml_finance_panel import FEATURE_NAMES
from ..profit_pilot import FACTORS, POLICY, baseline, merged_month
from ..infra.publication import PublicationReader


def population_counts(con):
    validity = {key:'isfinite('+column+')' for key,column in FEATURE_NAMES.items()}
    validity['all_eight'] = '('+' AND '.join(validity.values())+')'
    result = {}
    for table in ('base_features','pilot_features'):
        expr = ','.join(f'count_if({check})' for check in validity.values())
        rows = con.execute(f"""SELECT price_volume_valid,count(*),{expr}
            FROM {table} GROUP BY price_volume_valid""").fetchall()
        for pool in ('all','price_volume'):
            subset = [row for row in rows if pool=='all' or row[0]]
            result[table,pool] = [sum(row[i] or 0 for row in subset) for i in range(1,2+len(validity))]
    return result, list(validity)


def checked_month(con, reader, month, original, supplement):
    merged_month(con, reader, original, supplement)
    value = reader.json(supplement)
    if value['dependencies']['v9'] != original or value['dependencies']['month'] != month:
        raise ValueError('Monthly supplement points to a different baseline')
    bind_ref(con, reader, 'updates', value['outputs']['profit_amount_updates'])
    bind_ref(con, reader, 'old_money', reader.json(original)['outputs']['financial_inputs'])
    bad, dup = con.execute("""SELECT count(*) FILTER(WHERE old_final IS NOT NULL OR new_final IS NULL OR
        NOT isfinite(new_final) OR abs(new_final-(current_amount+fy_amount-prior_amount))>.001 OR
        current_amount IS NULL OR prior_amount IS NULL OR fy_amount IS NULL OR pub IS NULL OR
        pub>=trade_date OR last_day<trade_date OR first_disclosure IS NULL OR first_disclosure>=trade_date
        OR trade_date::DATE-report_period NOT BETWEEN 0 AND 250 OR part<>make_date(year(report_period)-1,12,31)
        OR month(report_period) NOT IN (3,6,9) OR nullif(witness,'') IS NULL),
        count(*)-count(DISTINCT(ord,family)) FROM updates""").fetchall()[0]
    if bad or dup:
        raise ValueError('Invalid historical profit reconstruction in '+month)
    null_formula = con.execute("""SELECT count(*) FROM pilot_changes p LEFT JOIN updates u
        USING(ord,security_id,stock_code,trade_date,report_period,family) LEFT JOIN old_money f
        ON (p.security_id,p.stock_code,p.trade_date,p.report_period)=(f.security_id,f.stock_code,f.trade_date,f.report_period)
        WHERE u.ord IS NULL OR p.numerator IS DISTINCT FROM u.new_final OR p.denominator IS NULL
        OR p.denominator<=0 OR p.new_value IS DISTINCT FROM p.numerator/p.denominator
        OR p.denominator IS DISTINCT FROM CASE p.factor
          WHEN 'ep' THEN f.vendor_positive_market_cap_cny
          WHEN 'parent_roe_ttm' THEN CASE WHEN f.parent_equity_end_cny>0 AND f.parent_equity_prior_end_cny>0
             THEN (f.parent_equity_end_cny+f.parent_equity_prior_end_cny)/2 END
          WHEN 'roa_ttm' THEN CASE WHEN f.assets_end_cny>0 AND f.assets_prior_end_cny>0
             THEN (f.assets_end_cny+f.assets_prior_end_cny)/2 END END""").fetchall()[0][0]
    if null_formula:
        raise ValueError('Unreconciled factor numerator or denominator in '+month)
    n, unique_key, unique_ord, eligible = con.execute("""SELECT count(*),count(DISTINCT(security_id,trade_date)),
        count(DISTINCT ord),count_if(price_volume_valid) FROM pilot_features""").fetchall()[0]
    original_stats=reader.json(original)['statistics']
    if (n,n,n,eligible or 0)!=(original_stats['rows'],unique_key,unique_ord,original_stats['price_volume']):
        raise ValueError('Frozen candidate key/count mismatch in '+month)
    counts, keys = population_counts(con)
    before_stats = {(r['pool'],r['factor']): r for r in original_stats['coverage']}
    cover = []
    for pool in ('all','price_volume'):
        n,*before = counts['base_features',pool]
        n2,*after = counts['pilot_features',pool]
        for key,b,a in zip(keys,before,after):
            prior = before_stats[pool,key]
            if n!=n2 or b!=(prior['after'] or 0) or n!=prior['denominator'] or a<b:
                raise ValueError('Historical counts disagree with formal V9')
            cover.append(dict(month=month,pool=pool,factor=key,denominator=n,before=b,after=a,
                              added=a-b,exited=0,coverage_pct=round(100*a/n,6) if n else None))
    checks = ' AND '.join('isfinite(p.'+name+')' for name in FEATURE_NAMES.values())
    old_checks = checks.replace('p.','b.')
    types = con.execute(f"""WITH day_tags AS (SELECT ord,bool_and(is_top50) AS top50,bool_and(is_pure) AS pure,
        bool_or(category='original') AS requires_original FROM pilot_changes GROUP BY 1),
        details AS (SELECT factor,is_top50 top50,is_pure pure,category='original' requires_original,price_volume_valid
          FROM pilot_changes UNION ALL SELECT 'all_eight',t.top50,t.pure,t.requires_original,p.price_volume_valid
          FROM day_tags t JOIN pilot_features p USING(ord) JOIN base_features b USING(ord)
          WHERE {checks} AND NOT coalesce(({old_checks}),false))
        SELECT factor,top50,pure,requires_original,count(*),count_if(price_volume_valid) FROM details GROUP BY ALL""").fetchall()
    amounts = con.execute("""SELECT family,is_top50,is_pure,category,count(*),count_if(price_volume_valid)
        FROM updates GROUP BY 1,2,3,4""").fetchall()
    outputs = reader.json(original)['outputs']
    bind_ref(con,reader,'old_gaps',outputs['gap_decisions'])
    choices = ' '.join(f"WHEN '{k}' THEN p.{col}" for k,col in FEATURE_NAMES.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE remaining AS SELECT g.ord,g.factor,p.price_volume_valid,
        CASE WHEN u.new_final IS NOT NULL AND g.factor='roa_ttm' AND
           (m.assets_end_cny IS NULL OR m.assets_prior_end_cny IS NULL) THEN 'asset_endpoint_missing'
        WHEN u.new_final IS NOT NULL AND g.factor='parent_roe_ttm' AND
           (m.parent_equity_end_cny IS NULL OR m.parent_equity_prior_end_cny IS NULL) THEN 'equity_endpoint_missing'
        ELSE g.reason END reason
        FROM old_gaps g JOIN pilot_features p USING(ord,security_id,stock_code,trade_date)
        LEFT JOIN updates u ON u.ord=g.ord AND (u.family='parent' AND g.factor IN ('ep','parent_roe_ttm')
            OR u.family='consolidated' AND g.factor='roa_ttm')
        LEFT JOIN old_money m ON (m.security_id,m.stock_code,m.trade_date)=(p.security_id,p.stock_code,p.trade_date)
        WHERE g.disposition<>'recovered' AND NOT coalesce(isfinite(CASE g.factor {choices} END),false)""")
    reasons = con.execute("""SELECT factor,reason,count(*),count_if(price_volume_valid) FROM remaining GROUP BY 1,2""").fetchall()
    combos = con.execute("""WITH days AS (SELECT ord,price_volume_valid,string_agg(factor,',' ORDER BY factor) missing
            FROM remaining GROUP BY 1,2) SELECT missing,count(*),count_if(price_volume_valid) FROM days GROUP BY 1""").fetchall()
    for pool,index in [('all',1),('price_volume',2)]:
        item=next(v for v in cover if (v['pool'],v['factor'])==(pool,'all_eight'))
        if sum(row[index] or 0 for row in combos)!=item['denominator']-item['after']:
            raise ValueError('Unaccounted remaining security-days: '+month)
        for item in (v for v in cover if v['pool']==pool and v['factor']!='all_eight'):
            if sum(row[index+1] or 0 for row in reasons if row[0]==item['factor'])!=item['denominator']-item['after']:
                raise ValueError('Unaccounted remaining factor reasons: '+month)
    return cover,types,amounts,reasons,combos


def verify(settings, release):
    reader = PublicationReader(settings)
    pins, originals = baseline(reader)
    meta = reader.json(release)
    months = reader.json(meta['outputs']['months'])
    if meta['dependencies']['panel']!=pins['panel'] or set(originals)!=set(months):
        raise ValueError('Incomplete overlay')
    monthly, totals, by_route, by_amount = [], defaultdict(Counter), Counter(), Counter()
    remaining, combinations = Counter(), Counter()
    with duckdb.connect(config=CONNECT) as con:
        for month in sorted(originals):
            cover, types, amounts, reasons, combos = checked_month(con,reader,month,originals[month],months[month])
            for pool,idx in [('all',0),('price_volume',1)]:
                for factor,reason,*ns in reasons:
                    remaining[pool,factor,reason]+=ns[idx] or 0
                for key,*ns in combos:
                    combinations[pool,key]+=ns[idx] or 0
            monthly.extend(cover)
            for row in cover:
                for key in ('denominator','before','after','added','exited'):
                    totals[row['pool'],row['factor']][key]+=row[key]
            for src, counters in [(types,by_route),(amounts,by_amount)]:
                for name,top,pure,kind,n,pv in src:
                    category = ('original' if kind else 'batch') if src is types else kind
                    for pool,count in [('all',n),('price_volume',pv or 0)]:
                        counters[pool,name,top,pure,category]+=count
    for pool in ('all','price_volume'):
        for factor in (*FACTORS,'all_eight'):
            reconstructed = sum(n for k,n in by_route.items() if k[:2]==(pool,factor))
            if reconstructed!=totals[pool,factor]['added']:
                raise ValueError('Independent attribution did not reconcile: '+factor)
    policy = read(POLICY)
    if (totals['all','all_eight']['denominator'],totals['price_volume','all_eight']['denominator'])!=(
            policy['rows'],policy['price_volume_rows']):
        raise ValueError('Wrong denominators')
    def rows(counter,label):
        return [dict(pool=pool,**{label:name},top50=top,pure=pure,route=route,days=n)
                for (pool,name,top,pure,route),n in sorted(counter.items())]
    coverage = [dict(pool=pool,factor=factor,**counts) for (pool,factor),counts in totals.items()]
    return dict(schema=1, v9=pins['panel']['sha256'],panel=release['sha256'],months=len(months),
                coverage=coverage, factor_attribution=rows(by_route,'factor'),
                amount_attribution=rows(by_amount,'family'),
                remaining=[dict(pool=p,factor=k,reason=r,days=n) for (p,k,r),n in sorted(remaining.items()) if n],
                missing_combinations=[dict(pool=p,missing=k,days=n) for (p,k),n in sorted(combinations.items()) if n]),monthly


def export_public(summary, monthly):
    docs = PROJECT_ROOT/'docs'
    (docs/'profit_pilot_v1_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    with (docs/'profit_pilot_v1_monthly.csv').open('w',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(monthly[0]))
        writer.writeheader()
        writer.writerows(monthly)
