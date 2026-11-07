"""Seal untouched issuers, probabilities and the completed development receipt before any holdout retrieval."""
from collections import Counter
from datetime import timedelta

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .financial_exploration import PLAN, draw, inputs, rank
from .financial_filing_subjects import read
from .financial_repair_audit import BASE, POLICY, rule_hashes
from .lake import json_new,parquet_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference


def freeze_holdout(settings,development):
    spec,strict,reader,_,parts,_,_=inputs(settings)
    base=read(BASE); policy=read(POLICY)
    dev=read(development); rules=rule_hashes()
    if dev['dependencies']['purpose']!='development' or dev['dependencies']['audit']!=base['audit'] or dev['dependencies']['rules']!=rules:
        raise ValueError('must finish development replay with frozen adjudicator')
    deps=dict(protocol=sha256(PLAN),repair_protocol=sha256(POLICY),development=file_reference(settings,development),
              previous_frame=base['frame'],strict_campaign=strict['campaign'],implementation=sha256(__file__),rules=rules)
    root=settings.reports/'financial_repair_holdout_frames_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/'frame.json'
    with exclusive_file_lock(root/'freeze.lock'):
        if dest.exists():
            for ref in read(dest)['outputs'].values():
                reader.file(ref)
            return dest
        baseframe=reader.json(base['frame'])
        with duckdb.connect() as con:
            info=con.read_parquet(str(reader.file(baseframe['outputs']['issuer_metadata']))).df()
            dev_sids=set(con.read_parquet(str(reader.file(baseframe['outputs']['sample']))).df().security_id)
            days=con.execute('SELECT security_id,report_period,announced_on::DATE AS day,min(stock_code) AS symbol '
                'FROM read_parquet(?) GROUP BY ALL ORDER BY 1,2,3',[parts]).df()
        old_codes={c['symbol'] for c in reader.json(strict['campaign'])['issuers']}
        excluded=dev_sids|set(info.loc[info.stock_code.isin(old_codes),'security_id'])
        frame=info[~info.security_id.isin(excluded)].sort_values(['security_id','first_observed','stock_code'])
        universe=frame.drop_duplicates('security_id')[['security_id','stock_code','industry','board','stratum']].reset_index(drop=True)
        aliases=frame.groupby('security_id').stock_code.agg(list).to_dict()
        seed=policy['holdout_seed'];quota=policy['per_direction_quarter']
        rows=[]
        for quarter in pd.period_range(spec['first_period'],spec['last_period'],freq='Q'):
            q=str(quarter).lower()
            ds=days[days.report_period.eq(q)]
            for arm in ('forward','reverse'):
                pop=universe[universe.security_id.isin(ds.security_id)] if arm=='forward' else universe
                for p in draw(pop,q,arm,seed,quota):
                    sid=p['security_id'];day=None;prob=1.;role='directory_window'
                    if arm=='forward':
                        seq=ds[ds.security_id.eq(sid)].sort_values('day')
                        j=0
                        if len(seq)>1 and int(rank(seed,q,sid,'role'),16)%2:
                            j=1+int(rank(seed,q,sid,'date'),16)%(len(seq)-1)
                        day=seq.iloc[j].day.date();p['stock_code']=seq.iloc[j].symbol
                        lo,hi=day-timedelta(days=32),day+timedelta(days=32)
                        prob=1 if len(seq)==1 else .5 if j==0 else .5/(len(seq)-1)
                        role='first' if j==0 else 'later'
                    else:
                        lo,hi=(quarter+1).start_time.date(),(quarter+1).end_time.date()
                    rows.append(p | dict(day=str(day) if day else None,role=role,conditional_day_probability=prob,
                        window_start=str(lo),window_end=min(str(hi),spec['cutoff']),codes=[p['stock_code']] if day else aliases[sid],
                        package_id=rank(seed,arm,q,sid)[:24]))
        if len(rows)!=2*quota*len(set(days.report_period)) or excluded&{r['security_id'] for r in rows}:
            raise ValueError('overlap or insufficient sample')
        target=root/'sample.parquet'
        if not target.exists():
            parquet_new(pd.DataFrame(rows),target)
        else:
            with duckdb.connect() as con:
                restored=con.read_parquet(str(target)).df()
            if restored.package_id.tolist()!=[r['package_id'] for r in rows] or restored.weight.tolist()!=[r['weight'] for r in rows]:
                raise ValueError('incomplete holdout checkpoint differs')
        json_new(dest,dict(kind='financial_repair_holdout_frame_v2',dependencies=deps,rules=rules,created_at=utc_now(),
            outputs=dict(sample=file_reference(settings,target),issuer_metadata=baseframe['outputs']['issuer_metadata']),
            seed=seed,excluded_issuers=len(excluded),remaining_issuers=len(universe),selected_issuers=len({r['security_id'] for r in rows}),
            arms=dict(Counter(r['arm'] for r in rows)),expected_packages=len(rows)))
    return dest

