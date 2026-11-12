"""按单项指标只缺一个利润组成项的量价证券日排序，不读取收益或标签。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import PINS as V4
from .ml_profit_evidence import NAME
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import save


def rank(settings,*,current_panel=None):
    r = FrozenReader(settings)
    v = read(V4)
    deps = {k:v[k] for k in ('panel','periods','history')}
    deps['engine'] = sha256(Path(__file__))
    if current_panel:
        deps['current_panel'] = current_panel
    folder = settings.reports/NAME/'priority'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1600MB'}) as con:
            bind(con,'pieces',[r.file(r.json(v['periods'])['outputs']['components'])])
            bind(con,'lookup',[r.file(r.json(v['history'])['outputs']['lookup_audit'])])
            bind(con,'baseline_days',[r.file(r.json(ref)['outputs']['audit']) for ref in r.json(v['panel'])['months'].values()])
            if current_panel:
                panel = r.json(current_panel)
                if panel['dependencies']['previous']!=v['panel']:
                    raise ValueError('different candidate universe for remaining gaps')
                bind(con,'published',[r.file(r.json(ref)['outputs']['model_features']) for ref in panel['months'].values()])
                con.execute("""CREATE TEMP VIEW days AS SELECT a.* REPLACE(
                    p.parent_earnings_yield_ttm AS ep,p.parent_roe_ttm AS parent_roe_ttm,p.consolidated_roa_ttm AS roa_ttm)
                    FROM baseline_days a JOIN published p USING(security_id,stock_code,trade_date)""")
            else:
                con.execute('CREATE TEMP VIEW days AS FROM baseline_days')
            con.execute("""CREATE TEMP TABLE need AS SELECT security_id,report_period period,h0_tick tick,
                coalesce(count_if(ep IS NULL AND usable_cap>0),0) ep_n,
                coalesce(count_if(parent_roe_ttm IS NULL AND eq_end>0 AND eq_prior>0),0) roe_n,
                coalesce(count_if(roa_ttm IS NULL AND asset_end>0 AND asset_prior>0),0) roa_n
                FROM days WHERE price_volume_valid AND read_current AND kind='general_only' AND
                (ep IS NULL OR parent_roe_ttm IS NULL OR roa_ttm IS NULL) GROUP BY ALL""")
            con.execute("""CREATE TEMP TABLE slots AS SELECT p.*,CASE WHEN role LIKE 'parent%' THEN 'parent' ELSE 'net' END family,
                count(*) FILTER(WHERE amount IS NULL) OVER(PARTITION BY p.security_id,p.period,p.tick,family) missing
                FROM pieces p WHERE role IN ('parent0','parent4','parent_fy','net0','net4','net_fy')
                AND (month(period)<>12 OR role IN ('parent0','net0'))""")
            path = out/'priority.parquet'
            save(con,"""WITH ranked AS (SELECT p.security_id,p.part,l.first_disclosure,
                sum(CASE WHEN family='parent' THEN ep_n ELSE 0 END)::BIGINT ep,
                sum(CASE WHEN family='parent' THEN roe_n ELSE 0 END)::BIGINT roe,
                sum(CASE WHEN family='net' THEN roa_n ELSE 0 END)::BIGINT roa
                FROM slots p JOIN need n USING(security_id,period,tick) JOIN lookup l USING(security_id,part,term)
                WHERE p.missing=1 AND p.amount IS NULL AND p.compatible AND p.route IS DISTINCT FROM 'same_day_amount_conflict'
                AND l.flag='1' AND l.first_disclosure::VARCHAR=l.declared AND l.periodic AND l.raw_present GROUP BY ALL)
                SELECT *,row_number() OVER(ORDER BY ep+roe+roa DESC,security_id,part) priority FROM ranked ORDER BY priority""",path)
            nums = con.execute("""SELECT count(*) FILTER(WHERE ep+roe+roa>0),count_if(ep>0),sum(ep),
                count_if(roe>0),sum(roe),count_if(roa>0),sum(roa) FROM read_parquet(?)""",[str(path)]).fetchall()[0]
        return dict(priority=path),dict(company_periods=nums[0],single_missing={
            factor:dict(company_periods=nums[1+2*i],security_days=nums[2+2*i])
            for i,factor in enumerate(('ep','roe','roa'))},weight='separate factor-days, may overlap across factors')
    with exclusive_file_lock(settings.state/'ml-profit-v5-priority.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def selected(settings,priority):
    r = FrozenReader(settings)
    with duckdb.connect() as con:
        bind(con,'candidates',[r.file(r.json(priority)['outputs']['priority'])])
        return con.sql('SELECT security_id,part,first_disclosure FROM candidates WHERE priority<=12 ORDER BY priority').fetchall()
