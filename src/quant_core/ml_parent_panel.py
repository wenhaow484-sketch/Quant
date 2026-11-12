"""按原证券日发布一份可复用的归母 TTM 金额，同时供 EP、ROE 和后续因子读取。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_panel import FEATURE_NAMES,ratio
from .ml_finance_plan import PINS as V4
from .ml_parent_review import NAME,V5
from .ml_profit_panel import period_states
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY,save

EP=FEATURE_NAMES['ep']
ROE=FEATURE_NAMES['parent_roe_ttm']


def build_states(settings,versions):
    r=FrozenReader(settings)
    v5=read(V5)
    deps=dict(versions=versions,previous_evidence=v5['evidence'],periods=read(V4)['periods'],engine=sha256(Path(__file__)),
              formula_rules={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('ml_profit_panel','ml_finance_periods','ml_finance_panel')})
    folder=settings.reports/NAME/'states'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1700MB'}) as c:
            orig=r.json(deps['periods'])['outputs']
            extra=r.json(versions)['outputs']
            for tbl,ref in [('periods',orig['periods']),('pieces',orig['components']),('current_proofs',extra['proofs']),
                            ('guards',extra['comparison_guards']),('legacy_proofs',r.json(v5['evidence'])['outputs']['proofs'])]:
                bind(c,tbl,[r.file(ref)])
            overlap=c.sql("""SELECT count(*) FROM current_proofs p JOIN legacy_proofs l USING(security_id,part,term)
                WHERE p.pub<coalesce(l.last_signal_day,DATE '9999-12-31') AND l.pub<coalesce(p.last_signal_day,DATE '9999-12-31')
                AND abs(p.amt-l.amt)>=0.005""").fetchall()[0][0]
            if overlap:
                raise ValueError('contradictory overlapping V5 and V6 evidence')
            cols='security_id,part,term,pub,amt,route,witness,last_signal_day'
            c.execute(f"""CREATE TEMP VIEW proofs AS SELECT {cols} FROM current_proofs UNION ALL SELECT {cols} FROM legacy_proofs
                WHERE term IN ('parent_profit','parent_equity')""")
            period_states(c)
            c.execute("""CREATE TEMP TABLE lineage AS SELECT x.security_id,x.period,x.base_tick,x.tick,x.hi,x.role,x.part,x.term,
                x.amount,coalesce(x.pub,o.pub) public_day,coalesce(x.route,o.route) route,
                coalesce(x.witness,o.witness) witness, o.member old_member,o.locator old_locator FROM combined x
                JOIN pieces o ON (x.security_id,x.period,x.base_tick,x.role)=(o.security_id,o.period,o.tick,o.role)
                WHERE x.role IN ('parent0','parent_fy','parent4','equity','equity_py') AND
                (month(x.period)<>12 OR x.role NOT IN ('parent_fy','parent4'))""")
            # 公告已证明的比较期重述不能错挂到本期。配套旧利润、权益尚缺同口径版本时，按信号日隔离。
            c.execute("""CREATE TEMP TABLE conflicts AS SELECT l.security_id,l.period,l.base_tick,l.tick,
                min(g.pub) FILTER(WHERE l.role LIKE 'parent%' AND (
                    (l.part=g.part AND l.amount IS DISTINCT FROM g.expected_after) OR
                    (g.scope_change AND l.period=g.review_period AND l.role IN ('parent4','parent_fy') AND l.part<>g.part
                    AND l.public_day<g.pub))) profit_block,
                min(g.pub) FILTER(WHERE g.scope_change AND l.period=g.review_period AND l.role IN ('equity','equity_py')
                    AND l.public_day<g.pub) equity_block
                FROM lineage l JOIN guards g ON l.security_id=g.security_id AND (l.part=g.part OR l.period=g.review_period)
                GROUP BY ALL""")
            outputs={k:out/(k+'.parquet') for k in ('states','components')}
            save(c,"""SELECT s.*,g.profit_block,g.equity_block FROM states s LEFT JOIN conflicts g
                USING(security_id,period,base_tick,tick) ORDER BY security_id,period,base_tick,tick""",outputs['states'])
            save(c,'FROM lineage ORDER BY security_id,period,base_tick,tick,role',outputs['components'])
        return outputs,dict(overlapping_amount_conflicts=overlap)
    with exclusive_file_lock(settings.state/'ml-parent-v6-states.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def calculate(c):
    c.execute("""CREATE TEMP VIEW dated AS SELECT a.security_id,a.stock_code,a.trade_date,a.signal_day,a.feature_available_at,
        a.report_period,a.report_age_days,a.first_disclosure,a.h0_tick AS base_tick,a.v3_tick,
        a.usable_cap,a.price_volume_valid,s.tick AS evidence_tick,s.parent_proof,s.profit_block,s.equity_block,
        coalesce(a.parent_amount,d.parent_cny) inherited_amount,
        CASE WHEN a.parent_amount IS NOT NULL THEN 'v4_reported_parent'
             WHEN d.parent_cny IS NOT NULL THEN coalesce(d.parent_proof,'v5_reported_parent') END inherited_route,
        coalesce(a.eq_end,d.eq_end,s.equity) eq_end,coalesce(a.eq_prior,d.eq_prior,s.equity_py) eq_prior,
        a.on_time AND a.first_disclosure<a.signal_day AND a.signal_day-a.report_period BETWEEN 0 AND 250 AS timely,
        coalesce(a.read_current AND a.kind='general_only' AND a.h0_tick=s.base_tick AND a.signal_day<=s.hi,false) can_supplement,
        s.new_parent FROM audit a LEFT JOIN previous_delta d USING(security_id,stock_code,trade_date)
        ASOF LEFT JOIN states s ON (a.security_id,a.report_period,a.h0_tick)=(s.security_id,s.period,s.base_tick)
          AND a.signal_day>=s.tick""")
    c.execute("""CREATE TEMP TABLE amounts AS SELECT dated.*,
        CASE WHEN timely THEN coalesce(inherited_amount,CASE WHEN can_supplement
             AND (profit_block IS NULL OR signal_day<=profit_block) THEN new_parent END) END AS parent_profit_ttm_cny,
        CASE WHEN timely AND inherited_amount IS NOT NULL THEN inherited_route
             WHEN timely AND can_supplement AND new_parent IS NOT NULL AND (profit_block IS NULL OR signal_day<=profit_block)
                  THEN parent_proof END AS source,
        coalesce(timely AND can_supplement AND inherited_amount IS NULL AND new_parent IS NOT NULL AND
                 (profit_block IS NULL OR signal_day<=profit_block),false) AS recovered_numerator
        FROM dated""")
    c.execute(f"""CREATE TEMP TABLE changes AS SELECT a.security_id,a.stock_code,a.trade_date,a.source,a.report_period,
        a.base_tick,a.evidence_tick,a.parent_profit_ttm_cny,a.usable_cap,a.eq_end,a.eq_prior,
        CASE WHEN f.{EP} IS NULL AND a.usable_cap>0 THEN a.parent_profit_ttm_cny/a.usable_cap END ep,
        CASE WHEN f.{ROE} IS NULL AND (a.equity_block IS NULL OR a.signal_day<=a.equity_block) THEN
            {ratio('a.parent_profit_ttm_cny','a.eq_end','a.eq_prior')} END roe
        FROM amounts a JOIN old f USING({KEY}) WHERE a.recovered_numerator""")


def monthly(r,bref,vref,state_file,out):
    b=r.json(bref)['outputs']
    v=r.json(vref)
    with duckdb.connect(config={'threads':3,'memory_limit':'1600MB'}) as c:
        for name,path in [('states',state_file),('audit',r.file(b['audit'])),('previous_delta',r.file(v['outputs']['delta'])),
                          ('fallback',r.file(v['outputs']['ttm_fallbacks']))]:
            bind(c,name,[path])
        c.read_parquet(str(r.file(v['outputs']['model_features'])),file_row_number=True).create_view('old')
        calculate(c)
        c.execute(f"""CREATE TEMP TABLE result AS SELECT f.* REPLACE (
            coalesce(f.{EP},d.ep) AS {EP},coalesce(f.{ROE},d.roe) AS {ROE})
            FROM old f LEFT JOIN changes d USING({KEY})""")
        paths={k:out/(k+'.parquet') for k in ('model_features','parent_amounts','ttm_fallbacks','delta')}
        save(c,'SELECT * EXCLUDE(file_row_number) FROM result ORDER BY file_row_number',paths['model_features'])
        save(c,f"""SELECT a.security_id,a.stock_code,a.trade_date,a.price_volume_valid,a.report_period,a.report_age_days,
            a.first_disclosure,a.base_tick,a.v3_tick,a.evidence_tick,a.source,a.parent_profit_ttm_cny,
            a.recovered_numerator FROM amounts a JOIN old f USING({KEY}) ORDER BY f.file_row_number""",paths['parent_amounts'])
        save(c,'FROM changes WHERE ep IS NOT NULL OR roe IS NOT NULL ORDER BY trade_date,stock_code,security_id',paths['delta'])
        back=[]
        for internal,col in [('ep',EP),('parent_roe_ttm',ROE)]:
            for name in c.table('fallback').columns:
                if name==internal+'_with_fallback':
                    back.append(f'coalesce(n.{col},b.{internal}_back_value) AS {name}')
                elif name.startswith(internal+'_'):
                    back.append(f'CASE WHEN n.{col} IS NULL THEN b.{name} END AS {name}')
        save(c,f"""SELECT b.* REPLACE ({','.join(back)}) FROM fallback b JOIN result n USING({KEY})
            ORDER BY n.file_row_number""",paths['ttm_fallbacks'])
        stats=dict(rows=v['statistics']['rows'],price_volume=v['statistics']['price_volume'],coverage=[])
        measured=c.sql('SELECT count(*),count(DISTINCT(security_id,stock_code,trade_date)),count_if(price_volume_valid) FROM result').fetchall()[0]
        if measured!=(stats['rows'],stats['rows'],stats['price_volume']):
            raise ValueError('V5 candidate population changed')
        groups={k:[n] for k,n in FEATURE_NAMES.items()}
        groups.update(valuation=[FEATURE_NAMES[k] for k in ('size','bp','ep')],all_eight=list(FEATURE_NAMES.values()))
        for pool,where in [('all','true'),('price_volume','o.price_volume_valid')]:
            metrics=[f"count_if({' AND '.join(prefix+'.'+x+' IS NOT NULL' for x in fields)})" for fields in groups.values()
                     for prefix in ('o','n')]
            data=c.sql(f"SELECT {','.join(metrics)} FROM old o JOIN result n USING(file_row_number) WHERE {where}").fetchall()[0]
            for i,factor in enumerate(groups):
                before,after=(int(x or 0) for x in data[2*i:2*i+2])
                stats['coverage'].append(dict(pool=pool,factor=factor,before=before,after=after,added=after-before,
                    denominator=stats['rows' if pool=='all' else 'price_volume']))
    return paths,stats


def build_panel(settings,versions):
    r=FrozenReader(settings)
    base=read(V4)['panel']
    previous=read(V5)['panel']
    states=build_states(settings,versions)
    deps=dict(previous=previous,baseline=base,states=states,versions=versions,engine=sha256(Path(__file__)))
    root=settings.mart/NAME/'panel'/fingerprint(deps)
    state_file=r.file(r.json(states)['outputs']['states'])
    olds=r.json(base)['months']
    prior=r.json(previous)['months']
    if list(olds)!=list(prior):
        raise ValueError('differing frozen months')
    months={}
    with exclusive_file_lock(settings.state/'ml-parent-v6-panel.lock'):
        for month,vref in prior.items():
            folder=root/month
            bref=olds[month]
            checkpoint(settings,r,folder,dict(**deps,month=month,parent_month=vref,base_month=bref),
                       lambda out:monthly(r,bref,vref,state_file,out))
            months[month]=file_reference(settings,folder/'manifest.json')
        path=root/'manifest.json'
        manifest=dict(kind=NAME,dependencies=deps,months=months)
        if not path.exists():
            json_new(path,manifest)
        if read(path)!=manifest:
            raise ValueError('inconsistent monthly publication')
    return file_reference(settings,path)
