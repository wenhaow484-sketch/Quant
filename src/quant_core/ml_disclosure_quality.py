"""Refresh the separate V8 quality visualization from frozen V7 reasons and V8 changes."""
from dataclasses import asdict,replace
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_panel import reason
from .ml_disclosure_queue import CONNECT,NAME,PROJECT_ROOT,ROLES8,V7,bind_ref,month_state,shared
from .published_experiments import PublicationReader
from .workbench_factors import active_factors
from .workbench_quality import summarize_rows


def quality(settings,pins):
    r=PublicationReader(settings)
    prior_ref=read(PROJECT_ROOT/'config/workbench_quality_v1.json')
    prior=r.json(prior_ref);v7=read(V7);before=r.json(v7['panel']);after=r.json(pins['panel'])
    if prior['dependencies']['finance']!=v7['panel'] or after['dependencies']['v7']!=v7['panel']:
        raise ValueError('Quality source versions do not match')
    items=tuple(replace(f,version='V8') if f.source=='finance' else f for f in active_factors())
    if any(prior['series'].get(f.key)!=asdict(f) for f in active_factors()):
        raise ValueError('Published V7 registry has changed')
    deps=dict(finance=pins['panel'],market=prior['dependencies']['market'],quality_before=prior_ref,
              engine=sha256(Path(__file__)),registry=fingerprint([asdict(f) for f in items]))
    root=settings.reports/NAME/'quality'/fingerprint(deps)
    with exclusive_file_lock(settings.state/(NAME+'-quality.lock')),duckdb.connect(config=CONNECT) as c:
        panels=shared(c,r,v7)
        months={}
        for month,mref in sorted(after['months'].items()):
            folder=root/month
            old=r.json(prior['months'][month]); cur=r.json(mref)
            def produce(out):
                original=r.json(old['outputs']['daily'])
                month_state(c,r,panels,month,before['months'][month])
                c.fetchall()
                bind_ref(c,r,'values8',cur['outputs']['model_features'])
                bind_ref(c,r,'delta8',cur['outputs']['delta'])
                vals=','.join(f'f.{x.column} AS {x.key}' for x in items if x.source=='finance')
                replacements=','.join(f'coalesce(d.{k},s.{k}) AS {k}' for k in (*ROLES8,'cash_net','parent_final','net_final'))
                c.execute(f"""CREATE OR REPLACE TEMP TABLE new_context AS SELECT s.* REPLACE({vals},{replacements})
                    FROM scored s JOIN values8 f USING(security_id,stock_code,trade_date) LEFT JOIN delta8 d ON d.ord=s.ord""")
                fin=[x for x in items if x.source=='finance']
                expressions=','.join(f"('{x.key}',CASE WHEN isfinite(s.{x.key}) THEN '@ok' ELSE {reason(x.key)} END)" for x in fin)
                rows=c.sql(f"""SELECT trade_date::DATE,'@pool','@ok',count_if(price_volume_valid)::BIGINT
                    FROM new_context GROUP BY 1 UNION ALL SELECT s.trade_date::DATE,t.factor,t.why,count(*)::BIGINT
                    FROM new_context s LEFT JOIN clocks m ON (s.security_id,s.stock_code,s.signal_day)=(m.security_id,m.stock_code,m.signal_day)
                    CROSS JOIN LATERAL (VALUES {expressions}) t(factor,why) WHERE s.price_volume_valid GROUP BY 1,2,3""").fetchall()
                daily,stats=summarize_rows([(d,k,w,n or 0) for d,k,w,n in rows],fin)
                if daily['dates']!=original['dates'] or daily['totals']!=original['totals']:
                    raise ValueError('Quality denominator or calendar changed')
                bind_ref(c,r,'reasons8',cur['outputs']['reasons'])
                check={x.key:{} for x in fin}
                for f,w,n in c.sql('SELECT factor,why,eligible FROM reasons8 WHERE eligible>0').fetchall():
                    check[f][w]=int(n)
                cov={x['factor']:x['after'] for x in cur['statistics']['coverage'] if x['pool']=='price_volume'}
                for x in items:
                    if x.source=='finance':
                        if stats[x.key]['ok']!=cov[x.key] or stats[x.key]['why']!=check[x.key]:
                            raise ValueError('Monthly and daily V8 statistics differ')
                    else:
                        stats[x.key]=old['statistics']['factors'][x.key]
                        daily['factors'][x.key]=original['factors'][x.key]
                path=out/'days.json';json_new(path,daily)
                return {'daily':path},dict(total=sum(daily['totals']),joint=cov['all_eight'],factors=stats)
            checkpoint(settings,r,folder,dict(run=fingerprint(deps),month=mref,previous=prior['months'][month]),produce)
            months[month]=file_reference(settings,folder/'manifest.json')
        path=root/'manifest.json'
        result=dict(kind='workbench_factor_quality_v1',dependencies=deps,months=months,series={x.key:asdict(x) for x in items})
        if not path.exists():
            json_new(path,result)
        if read(path)!=result:
            raise ValueError('Quality index conflict')
    return file_reference(settings,path)
