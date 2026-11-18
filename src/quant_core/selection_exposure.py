"""Point-date retrospective exposure of the published same-universe accounts."""
import json
from dataclasses import replace

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .lab_data import LabInputs
from .lab_store import source_pins
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader
from .reference_data import collect
from .reference_quality import check_keys, read_raw


CHECKPOINTS=('2025-12-31','2026-10-30')
SWITCH_DAYS=('2021-07-29','2021-07-30','2021-08-02','2021-12-10','2021-12-13')
SWITCH_SAMPLE=['000001.SZ','002411.SZ','300750.SZ','600256.SH','600519.SH','600811.SH']


def sector_snapshot(codes,day,intervals,point,catalog):
    """The dated interval and point queries must identify the same unique L1."""
    rows=pd.DataFrame({'stock_symbol':sorted(codes)})
    observed=pd.Timestamp(day)
    if intervals.empty or point.empty or catalog.empty:
        return rows.assign(sector=pd.NA)
    if not set(intervals.stock_symbol).union(point.stock_symbol)<=set(codes):
        raise ValueError('行业响应含请求外证券')
    start=pd.to_datetime(intervals.in_date,format='%Y%m%d',errors='raise')
    end=pd.to_datetime(intervals.out_date,format='%Y%m%d',errors='raise')
    active=intervals.loc[start.le(observed)&(end.isna()|end.gt(observed)),
                         ['stock_symbol','l1_code','l1_name']]
    active=active.loc[~active.stock_symbol.duplicated(keep=False)]
    point=point.loc[~point.stock_symbol.duplicated(keep=False)]
    result=rows.merge(active,how='left',on='stock_symbol').merge(point,how='left',on='stock_symbol')
    check_keys(catalog,['industry_code'])
    names=catalog.set_index('industry_code').industry_name
    agrees=result.l1_code.eq(result.industry_code)&result.l1_name.eq(result.industry_name)
    result['sector']=result.l1_name.where(agrees & result.l1_name.eq(result.l1_code.map(names)))
    return result[['stock_symbol','sector']]


def exposure_rows(nav,holdings,sectors,caps):
    check_keys(holdings,['phase','security_id'])
    check_keys(caps,['stock_code','security_id'])
    check_keys(nav,['phase'])
    holdings=holdings.merge(caps,on=['stock_code','security_id'],how='left',validate='many_to_one')
    holdings=holdings.merge(sectors.rename(columns={'stock_symbol':'stock_code'}),on='stock_code',
                            how='left',validate='many_to_one')
    stats=[]
    for row in nav.itertuples():
        part=holdings.loc[holdings.phase.eq(row.phase)]
        total=part.value.sum()
        if not np.isclose(row.equity,row.cash+total,atol=1e-5,rtol=0):
            raise ValueError('暴露持仓与该相位净值无法对账')
        weight=part.value/total if total else part.value
        by_sector=weight.groupby(part.sector.fillna('未知')).sum().to_dict()
        stats.append(dict(phase=int(row.phase),invested_weight=float(total/row.equity),positions=len(part),
            top5_stock_weight=float(weight.nlargest(5).sum()) if total else None,
            stock_hhi=float(weight.pow(2).sum()) if total else None,
            median_cap_cny=float(part.a_share_cap_cny.median()) if part.a_share_cap_cny.notna().any() else None,
            cap_unknown=float(weight[part.a_share_cap_cny.isna()].sum()) if total else None,
            industry_unknown=float(weight[part.sector.isna()].sum()) if total else None,
            sector_stock_weights=by_sector))
    return stats


def build_exposures(settings):
    reader=PublicationReader(settings)
    release=json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_text(encoding='utf8'))
    historical=reader.json(release['historical'])
    data=LabInputs(settings,source_pins())
    capital=reader.json(json.loads((PROJECT_ROOT/'docs/research_reference_summary.json').read_text(encoding='utf8'))['dataset'])
    books={}; caps={}; market={}; scopes={day:SWITCH_SAMPLE for day in SWITCH_DAYS}
    with duckdb.connect() as con:
        for day in CHECKPOINTS:
            codes=set()
            for name,ref in historical['sources'].items():
                outputs=reader.json(ref)['results'][0]['account']['outputs']
                def day_rows(table):
                    return con.execute('SELECT * FROM read_parquet(?) WHERE date=CAST(? AS DATE)',
                                       [str(reader.file(outputs[table])),day]).df()
                nav,hold=day_rows('nav'),day_rows('holdings')
                if set(nav.phase)!=set(range(21)):
                    raise ValueError('暴露估值日未覆盖全部相位')
                books[day,name]=(nav,hold)
                codes.update(hold.stock_code)
            scopes[day]=sorted(codes)
            caps[day]=con.execute('SELECT security_id,stock_code,a_share_cap_cny FROM read_parquet(?) WHERE trade_date=CAST(? AS DATE)',
                                  [str(reader.file(capital['outputs']['capital_'+day[:7]])),day]).df()
            mart=reader.json(data.marts[day[:7]])['partition']
            pool=con.execute('''SELECT security_id,stock_code FROM read_parquet(?) WHERE trade_date=CAST(? AS DATE)
                                AND entry_candidate AND features_valid AND feature_available_at<earliest_decision_at''',
                             [str(reader.file(mart)),day]).df()
            joined=pool.merge(caps[day],how='left',on=['stock_code','security_id'],validate='one_to_one')
            market[day]=dict(candidates=len(pool),known_caps=int(joined.a_share_cap_cny.count()),
                             median_cap_cny=float(joined.a_share_cap_cny.median()))
    tasks=[]
    for day,codes in scopes.items():
        base=dict(reference='sws_2021',date=day)
        tasks.append(dict(id=day+'_catalog',method='get_industry_detail',params=base|dict(level='L1',fields=[])))
        for n in range(0,len(codes),250):
            subset=base|dict(stock_symbol=codes[n:n+250])
            tasks.extend([dict(id=f'{day}_interval_{n}',method='get_industry_constituents',params=subset|dict(fields=[])),
                          dict(id=f'{day}_point_{n}',method='get_stock_industry',params=subset|dict(level='L1'))])
    path=collect(replace(settings,catalog=settings.state/'selection_industry_v1.duckdb'),tasks)
    receipt=file_reference(settings,path)
    by_day={}
    for row in reader.json(receipt)['results']:
        if row['status'] not in ('OK','EMPTY'):
            raise ValueError('行业接口未完整返回，采集日志已保存')
        raw,_=read_raw(reader,row['record'])
        day,kind,*_=row['task']['id'].split('_')
        by_day.setdefault(day,{}).setdefault(kind,[]).append(raw)
    sectors={}; switches=[]; previous=None
    for day in scopes:
        obs=by_day[day]
        sectors[day]=sector_snapshot(scopes[day],day,*(pd.concat(obs[k],ignore_index=True) for k in ('interval','point','catalog')))
        if day in SWITCH_DAYS:
            current=sectors[day].set_index('stock_symbol').sector
            overlapping=current.notna() & previous.notna() if previous is not None else current.notna() & False
            switches.append(dict(date=day,asked=len(current),matched=int(current.count()),comparable=int(overlapping.sum()),
                changed=int(current[overlapping].ne(previous[overlapping]).sum()) if previous is not None else None))
            previous=current
    observations={day:{name:exposure_rows(*books[day,name],sectors[day],caps[day])
                       for name in historical['sources']} for day in CHECKPOINTS}
    report=dict(kind='selection_exposure_v1',historical=release['historical'],industry_receipts=receipt,
        checkpoints=list(CHECKPOINTS),switch_check=switches,candidate_cap=market,exposures=observations,
        available_at_verified=False,sector_weight_denominator='invested_stock_value',
        source_files=list(reader.inputs.values()),research_ready=False)
    return file_reference(settings,immutable_report(settings,'selection_exposure',report))
