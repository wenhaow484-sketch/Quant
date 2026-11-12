"""V5 在 V4 的原主期、组成期和信号日上补已核实的空值，并保留完整月度候选。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_panel import FEATURE_NAMES,ratio
from .ml_finance_periods import ttm_sql
from .ml_finance_plan import PINS as V4, TTM_FACTORS
from .ml_profit_evidence import NAME
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY,save

SLOTS = ('parent0','parent_fy','parent4','net0','net_fy','net4','equity','equity_py','assets','assets_py')


def period_states(con):
    con.execute("""CREATE TEMP TABLE windows AS SELECT security_id,period,tick AS base_tick,
        least(through_day,lead(tick) OVER (PARTITION BY security_id,period ORDER BY tick)-1) AS hi FROM periods""")
    con.execute("""CREATE TEMP TABLE eligible AS SELECT w.*,c.role,c.part,c.term,
        p.pub,p.amt,p.route,p.witness,p.last_signal_day
        FROM windows w JOIN pieces c ON (c.security_id,c.period,c.tick)=(w.security_id,w.period,w.base_tick)
        JOIN proofs p ON (p.security_id,p.part,p.term)=(c.security_id,c.part,c.term)
        WHERE c.amount IS NULL AND c.compatible AND c.route IS DISTINCT FROM 'same_day_amount_conflict'
        AND p.pub<w.hi AND (p.last_signal_day IS NULL OR p.last_signal_day>=w.base_tick)
        AND c.role IN ('parent0','parent_fy','parent4','net0','net_fy','net4','equity','equity_py','assets','assets_py')
        AND (month(c.period)<>12 OR c.role NOT IN ('parent_fy','parent4','net_fy','net4'))""")
    con.execute("""CREATE TEMP TABLE ticks AS SELECT DISTINCT security_id,period,base_tick,hi,base_tick AS tick FROM eligible
        UNION SELECT security_id,period,base_tick,hi,pub+1 FROM eligible WHERE pub+1 BETWEEN base_tick AND hi
        UNION SELECT security_id,period,base_tick,hi,last_signal_day+1 FROM eligible WHERE last_signal_day+1 BETWEEN base_tick AND hi""")
    slots = ','.join("'"+s+"'" for s in SLOTS)
    con.execute(f"""CREATE TEMP TABLE combined AS SELECT t.*,c.role,c.part,c.term,c.amount old_amount,
        coalesce(c.amount,e.amt) amount,e.route,e.pub,e.witness,c.compatible
        FROM ticks t JOIN pieces c ON (c.security_id,c.period,c.tick)=(t.security_id,t.period,t.base_tick)
        LEFT JOIN eligible e ON (e.security_id,e.period,e.base_tick,e.role)=(t.security_id,t.period,t.base_tick,c.role)
          AND e.pub<t.tick AND (e.last_signal_day IS NULL OR t.tick<=e.last_signal_day)
        WHERE c.role IN ({slots}) QUALIFY row_number() OVER(PARTITION BY t.security_id,t.period,t.base_tick,t.tick,c.role
            ORDER BY e.pub DESC,CASE e.route WHEN 'targeted_filing' THEN 1 WHEN 'archived_filing' THEN 2
            WHEN 'same_day_directed_after' THEN 3 ELSE 4 END,e.witness)=1""")
    fields = ','.join(f"max(amount) FILTER(WHERE role='{k}') AS {k}" for k in SLOTS)
    routes = ','.join(f"string_agg(DISTINCT route,'+' ORDER BY route) FILTER(WHERE {test}) AS {family}_proof"
                      for family,test in [('parent',"role LIKE 'parent%'"),('net',"role LIKE 'net%'"),
                                          ('book',"role LIKE 'equity%'"),('asset',"role LIKE 'assets%'")])
    con.execute(f"""CREATE TEMP TABLE matrix AS SELECT security_id,period,base_tick,tick,hi,{fields},{routes}
        FROM combined GROUP BY security_id,period,base_tick,tick,hi""")
    con.execute(f"""CREATE TEMP TABLE states AS SELECT *,
        CASE WHEN parent_proof IS NOT NULL THEN {ttm_sql('parent')[0]} END new_parent,
        CASE WHEN net_proof IS NOT NULL THEN {ttm_sql('net')[0]} END new_net FROM matrix""")
    if con.sql("""SELECT count(*) FROM combined WHERE route IS NOT NULL AND (old_amount IS NOT NULL
            OR NOT compatible OR pub>=tick OR tick>hi OR amount IS NULL)""").fetchall()[0][0]:
        raise ValueError('invalid component evidence window')


def build_states(settings,evidence):
    r = FrozenReader(settings)
    parent = read(V4)
    deps = dict(evidence=evidence,periods=parent['periods'],engine=sha256(Path(__file__)),
                formulas={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('ml_finance_periods','ml_finance_panel')})
    folder = settings.reports/NAME/'periods'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1800MB'}) as con:
            for k,ref in [('periods',r.json(deps['periods'])['outputs']['periods']),
                          ('pieces',r.json(deps['periods'])['outputs']['components']),
                          ('proofs',r.json(evidence)['outputs']['proofs'])]:
                bind(con,k,[r.file(ref)])
            period_states(con)
            paths = {k:out/(k+'.parquet') for k in ('states','used_components')}
            save(con,'FROM states ORDER BY security_id,period,base_tick,tick',paths['states'])
            save(con,'FROM combined WHERE route IS NOT NULL ORDER BY security_id,period,base_tick,tick,role',paths['used_components'])
            n = con.sql('SELECT count(*) FROM states').fetchall()[0][0]
        return paths,dict(states=n)
    with exclusive_file_lock(settings.state/'ml-profit-v5-periods.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def daily_delta(con):
    # 使用 V4 当日已选的主期及分母。只对原先为空且有新组成项的三个指标计算。
    con.execute("""CREATE TEMP TABLE amounts AS SELECT a.security_id,a.stock_code,a.trade_date,a.report_period,
        a.h0_tick base_tick,s.tick,s.parent_proof,s.net_proof,s.book_proof,s.asset_proof,a.usable_cap,
        coalesce(a.parent_amount,s.new_parent) parent_cny,coalesce(a.net_amount,s.new_net) net_cny,
        coalesce(a.eq_end,s.equity) eq_end,coalesce(a.eq_prior,s.equity_py) eq_prior,
        coalesce(a.asset_end,s.assets) asset_end,coalesce(a.asset_prior,s.assets_py) asset_prior,
        a.ep AS old_ep,a.parent_roe_ttm AS old_roe,a.roa_ttm AS old_roa
        FROM audit a ASOF JOIN states s ON a.security_id=s.security_id AND a.report_period=s.period
        AND a.h0_tick=s.base_tick AND a.signal_day>=s.tick
        WHERE a.read_current AND a.on_time AND a.kind='general_only' AND a.signal_day<=s.hi
        AND a.first_disclosure<a.signal_day AND a.signal_day-a.report_period BETWEEN 0 AND 250
        AND (a.ep IS NULL OR a.parent_roe_ttm IS NULL OR a.roa_ttm IS NULL)""")
    con.execute(f"""CREATE TEMP TABLE delta AS SELECT * FROM (SELECT *,
        CASE WHEN old_ep IS NULL AND parent_proof IS NOT NULL AND usable_cap>0 THEN parent_cny/usable_cap END ep,
        CASE WHEN old_roe IS NULL AND (parent_proof IS NOT NULL OR book_proof IS NOT NULL)
             THEN {ratio('parent_cny','eq_end','eq_prior')} END parent_roe_ttm,
        CASE WHEN old_roa IS NULL AND (net_proof IS NOT NULL OR asset_proof IS NOT NULL)
             THEN {ratio('net_cny','asset_end','asset_prior')} END roa_ttm FROM amounts)
        WHERE ep IS NOT NULL OR parent_roe_ttm IS NOT NULL OR roa_ttm IS NOT NULL""")


def month(r,ref,state_file,out):
    source = r.json(ref)
    with duckdb.connect(config={'threads':3,'memory_limit':'1400MB'}) as con:
        for k in ('audit','ttm_fallbacks'):
            bind(con,k,[r.file(source['outputs'][k])])
        con.read_parquet(str(r.file(source['outputs']['model_features'])),file_row_number=True).create_view('old')
        bind(con,'states',[state_file])
        daily_delta(con)
        paths = {k:out/(k+'.parquet') for k in ('model_features','ttm_fallbacks','delta')}
        select = ','.join(f'coalesce(o.{FEATURE_NAMES[k]},d.{k}) AS {FEATURE_NAMES[k]}' for k in TTM_FACTORS)
        changed = ','.join(FEATURE_NAMES[k] for k in TTM_FACTORS)
        con.execute(f"""CREATE TEMP VIEW joined AS SELECT o.* REPLACE ({select}) FROM old o LEFT JOIN delta d USING({KEY})""")
        # REPLACE 保持 V4 的所有列及顺序；物理行序沿用父分区。
        save(con,'SELECT * EXCLUDE(file_row_number) FROM joined ORDER BY file_row_number',paths['model_features'])
        back = []
        for k in TTM_FACTORS:
            col = FEATURE_NAMES[k]
            for field in con.table('ttm_fallbacks').columns:
                if field.startswith(k+'_') and field!=k+'_with_fallback':
                    back.append(f'CASE WHEN j.{col} IS NULL THEN b.{field} END AS {field}')
            back.append(f'coalesce(j.{col},b.{k}_back_value) AS {k}_with_fallback')
        save(con,f"""SELECT b.* REPLACE ({','.join(back)}) FROM ttm_fallbacks b
            JOIN joined j USING({KEY}) ORDER BY j.file_row_number""",paths['ttm_fallbacks'])
        save(con,'FROM delta ORDER BY trade_date,stock_code,security_id',paths['delta'])
        # 逐行核对原物理顺序、未变列、已有有限值。空值不能变成 0。
        con.read_parquet(str(paths['model_features']),file_row_number=True).create_view('written')
        protected = [c for c in con.table('old').columns if c not in changed.split(',') and c!='file_row_number']
        checks = [f'o.{c} IS DISTINCT FROM n.{c}' for c in protected]
        checks += [f'(o.{c} IS NOT NULL AND o.{c} IS DISTINCT FROM n.{c}) OR (n.{c} IS NOT NULL AND NOT isfinite(n.{c}))'
                   for c in changed.split(',')]
        if con.sql('SELECT count(*) FROM old o FULL JOIN written n USING(file_row_number) WHERE '
                   +' OR '.join(checks)).fetchall()[0][0]:
            raise ValueError('V4 key, order or previously published value changed')
        stats = dict(rows=source['statistics']['rows'],price_volume=source['statistics']['price_volume'],coverage=[])
        if con.sql('SELECT count(*),count(DISTINCT(security_id,stock_code,trade_date)),count_if(price_volume_valid) FROM written').fetchall()[0] != (
                stats['rows'],stats['rows'],stats['price_volume']):
            raise ValueError('monthly denominator changed')
        groups = {k:[v] for k,v in FEATURE_NAMES.items()}
        groups.update(valuation=[FEATURE_NAMES[k] for k in ('size','bp','ep')],all_eight=list(FEATURE_NAMES.values()))
        for pool,where in [('all','true'),('price_volume','o.price_volume_valid')]:
            sums = []
            for fields in groups.values():
                for pref in ('o','n'):
                    sums.append('count_if('+' AND '.join(f'{pref}.{f} IS NOT NULL' for f in fields)+')')
            vals = con.sql(f"SELECT {','.join(sums)} FROM old o JOIN written n USING(file_row_number) WHERE {where}").fetchall()[0]
            for i,k in enumerate(groups):
                before,after = (int(v or 0) for v in vals[2*i:2*i+2])
                stats['coverage'].append(dict(pool=pool,factor=k,before=before,after=after,added=after-before,
                                              denominator=stats['rows' if pool=='all' else 'price_volume']))
    return paths,stats


def build_panel(settings,evidence):
    r = FrozenReader(settings)
    states = build_states(settings,evidence)
    base = read(V4)['panel']
    deps = dict(previous=base,states=states,evidence=evidence,engine=sha256(Path(__file__)))
    root = settings.mart/NAME/'panel'/fingerprint(deps)
    sf = r.file(r.json(states)['outputs']['states'])
    months = {}
    with exclusive_file_lock(settings.state/'ml-profit-v5-panel.lock'):
        for m,ref in r.json(base)['months'].items():
            folder = root/m
            checkpoint(settings,r,folder,dict(**deps,month=m,parent=ref),lambda out:month(r,ref,sf,out))
            months[m] = file_reference(settings,folder/'manifest.json')
        target = root/'manifest.json'
        data = dict(kind=NAME,dependencies=deps,months=months)
        if not target.exists():
            json_new(target,data)
        if read(target)!=data:
            raise ValueError('published monthly manifests differ')
    return file_reference(settings,target)
