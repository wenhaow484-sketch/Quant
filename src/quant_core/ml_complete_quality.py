"""Build the daily quality index from the frozen V9 values and the same row-level gap ledger."""
from dataclasses import asdict, replace
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME, CONNECT, bind_ref, read
from .ml_disclosure_queue import RELEASE as V8
from .published_experiments import PublicationReader
from .workbench_factors import active_factors
from .workbench_quality import summarize_rows


def quality(settings, pins):
    reader = PublicationReader(settings)
    v8 = read(V8)
    before = reader.json(v8['quality'])
    panel = reader.json(pins['panel'])
    if before['dependencies']['finance'] != v8['panel'] or panel['dependencies']['baseline'] != v8['panel']:
        raise ValueError('Quality predecessors differ')
    if panel['dependencies']['stage'] != 'complete' or set(panel['months']) != set(before['months']):
        raise ValueError('Incomplete production panel')
    items = tuple(replace(f,version='V9') if f.source=='finance' else f for f in active_factors())
    financial = [f for f in items if f.source=='finance']
    deps = dict(finance=pins['panel'], quality_before=v8['quality'], market=before['dependencies']['market'],
                engine=sha256(Path(__file__)),registry=fingerprint([asdict(f) for f in items]))
    folder = settings.reports / NAME / 'quality' / fingerprint(deps)
    months = {}
    with exclusive_file_lock(settings.state/(NAME+'-quality.lock')), duckdb.connect(config=CONNECT) as con:
        for month, ref in sorted(panel['months'].items()):
            current = reader.json(ref)
            prior = reader.json(before['months'][month])
            def produce(out):
                previous = reader.json(prior['outputs']['daily'])
                bind_ref(con,reader,'features',current['outputs']['model_features'])
                bind_ref(con,reader,'gaps',current['outputs']['gap_days'])
                aggregate = ','.join('count_if(price_volume_valid AND isfinite('+f.column+'))' for f in financial)
                values = con.execute('SELECT trade_date::DATE,count_if(price_volume_valid),'+aggregate+
                                     ' FROM features GROUP BY 1 ORDER BY 1').fetchall()
                rows = []
                for day,total,*counts in values:
                    rows.append((day,'@pool','@ok',int(total or 0)))
                    rows.extend((day,f.key,'@ok',int(n or 0)) for f,n in zip(financial,counts))
                rows.extend(con.execute("SELECT trade_date::DATE,factor,reason,sum(eligible)::BIGINT FROM gaps "
                    "WHERE disposition<>'recovered' AND eligible>0 GROUP BY 1,2,3").fetchall())
                daily,stats = summarize_rows(rows,financial)
                if (daily['dates'],daily['totals']) != (previous['dates'],previous['totals']):
                    raise ValueError('V8 and V9 daily denominators differ')
                expected = {v['factor']:v['after'] for v in current['statistics']['coverage'] if v['pool']=='price_volume'}
                for f in items:
                    if f.source=='finance':
                        if stats[f.key]['ok'] != expected[f.key]:
                            raise ValueError(f'Monthly coverage differs for {f.key}')
                    else:
                        if before['series'][f.key]!=asdict(f):
                            raise ValueError('Market registry changed before quality rebuild')
                        stats[f.key] = prior['statistics']['factors'][f.key]
                        daily['factors'][f.key] = previous['factors'][f.key]
                path = out/'days.json'
                json_new(path,daily)
                return {'daily':path},dict(total=sum(daily['totals']),joint=expected['all_eight'],factors=stats)
            checkpoint(settings,reader,folder/month,dict(run=fingerprint(deps),month=ref,prior=before['months'][month]),produce)
            months[month]=file_reference(settings,folder/month/'manifest.json')
        path=folder/'manifest.json'
        result=dict(kind='workbench_factor_quality_v1',dependencies=deps,months=months,series={f.key:asdict(f) for f in items})
        if not path.exists():
            json_new(path,result)
        if read(path)!=result:
            raise ValueError('Conflicting V9 daily quality index')
    return file_reference(settings,path)
