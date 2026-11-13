"""V7 共享底稿和缺项队列。先在原证券日判定公式依赖，再按公司、组成期及科目去重。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_panel import FEATURE_NAMES
from .ml_finance_plan import PINS as V4
from .ml_parent_review import RELEASE as V6
from .ml_profit_evidence import RELEASE as V5
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY, save

NAME = 'ml_financial_coverage_v7'
RELEASE = PROJECT_ROOT / 'config/ml_coverage_release_v7.json'
# 组成期角色、底层科目、报告期相对位置。年末 TTM 只读取当年累计。
ROLES = {
    'parent0':('parent_profit','cur'), 'parent_fy':('parent_profit','fy'), 'parent4':('parent_profit','py'),
    'net0':('profit','cur'), 'net_fy':('profit','fy'), 'net4':('profit','py'),
    'equity':('parent_equity','cur'), 'equity_py':('parent_equity','py'),
    'assets':('assets','cur'), 'assets_py':('assets','py'), 'liabilities':('liabilities','cur'),
    'income':('revenue','cur'), 'income_py':('revenue','py'), 'ocf':('ocf','cur'), 'book':('ordinary_book','cur'),
}
PERIODS = {'cur':'report_period','py':"last_day(report_period-INTERVAL '1 year')::DATE",
           'fy':'make_date(year(report_period)-1,12,31)','day':'signal_day'}
SLOTS = {'size':(), 'bp':('book',), 'ep':('parent0','parent_fy','parent4'),
         'parent_roe_ttm':('parent0','parent_fy','parent4','equity','equity_py'),
         'roa_ttm':('net0','net_fy','net4','assets','assets_py'), 'revenue_yoy':('income','income_py'),
         'leverage':('liabilities','assets'), 'cash_profit':('ocf','net0')}
TTM = {'parent0':'parent_ttm', 'parent_fy':'parent_ttm', 'parent4':'parent_ttm',
       'net0':'net_ttm', 'net_fy':'net_ttm', 'net4':'net_ttm'}


def bind_ref(con, reader, name, ref):
    bind(con,name,[reader.file(ref)])


def prior_releases(reader):
    v4,v5,v6 = (read(x) for x in (V4,V5,V6))
    panels = [reader.json(x['panel']) for x in (v4,v5,v6)]
    if (panels[2]['dependencies']['baseline']!=v4['panel'] or
        panels[2]['dependencies']['previous']!=v5['panel'] or
        any(list(p['months'])!=list(panels[0]['months']) for p in panels[1:])):
        raise ValueError('inconsistent frozen candidate releases')
    return panels


def bind_shared(con,r,panels):
    base = read(V4)
    bind_ref(con,r,'periods',r.json(base['periods'])['outputs']['periods'])
    for name,p in zip(('s5','s6'),panels[1:]):
        bind_ref(con,r,name,r.json(p['dependencies']['states'])['outputs']['states'])


def baseline(con,r,panels,month):
    outputs=[r.json(p['months'][month])['outputs'] for p in panels]
    for name,ref in [('audit',outputs[0]['audit']),('d5',outputs[1]['delta']),('parent',outputs[2]['parent_amounts'])]:
        bind_ref(con,r,name,ref)
    con.read_parquet(str(r.file(outputs[2]['model_features'])),file_row_number=True).create_view('old',replace=True)
    flags=','.join('f.'+col+' AS old_'+factor for factor,col in FEATURE_NAMES.items())
    base=[]
    for col in TTM:
        supplement='s6' if col.startswith('parent') else 's5'
        base.append(f"coalesce(CASE WHEN ok{supplement[-1]} THEN {supplement}.{col} END,CASE WHEN a.read_current THEN t.{col} END) {col}")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE base AS SELECT f.file_row_number ord,a.security_id,a.stock_code,a.trade_date,
        a.signal_day,a.report_period,a.first_disclosure,a.kind,a.report_age_days,a.h0_tick,a.usable_cap cap,
        a.vendor_market_cap_cny raw_cap,a.cap_batch,a.book_reason,a.read_current,f.price_volume_valid,{flags},
        coalesce(a.security_id=a.stock_code AND a.on_time AND a.first_disclosure<a.signal_day
          AND a.signal_day-a.report_period BETWEEN 0 AND 250,false) timely,
        timely AND a.kind='general_only' general,
        general AND a.read_current AND a.signal_day<=s5.hi ok5,
        general AND a.read_current AND a.signal_day<=s6.hi ok6,
        coalesce(ok6 AND a.signal_day>s6.profit_block,false) parent_block,
        coalesce(ok6 AND a.signal_day>s6.equity_block,false) equity_block,
        p.parent_profit_ttm_cny parent_ttm,coalesce(a.net_amount,CASE WHEN ok5 THEN s5.new_net END) net_ttm,
        {','.join(base)},coalesce(a.net_ytd,CASE WHEN ok5 THEN s5.net0 END) cash_net,
        coalesce(a.eq_end,d.eq_end,CASE WHEN ok6 THEN s6.equity END,CASE WHEN ok5 THEN s5.equity END) equity,
        coalesce(a.eq_prior,d.eq_prior,CASE WHEN ok6 THEN s6.equity_py END,CASE WHEN ok5 THEN s5.equity_py END) equity_py,
        coalesce(a.asset_end,CASE WHEN ok5 THEN s5.assets END) assets,
        coalesce(a.asset_prior,CASE WHEN ok5 THEN s5.assets_py END) assets_py,
        a.income_ytd income,a.prior_income_ytd income_py,a.debt_end liabilities,a.ocf_ytd ocf,a.book_cny book
        FROM audit a JOIN old f USING({KEY}) JOIN parent p USING({KEY}) LEFT JOIN d5 d USING({KEY})
        LEFT JOIN periods t ON (a.security_id,a.report_period,a.h0_tick)=(t.security_id,t.period,t.tick)
        LEFT JOIN s6 ON (p.security_id,p.report_period,p.base_tick,p.evidence_tick)=(s6.security_id,s6.period,s6.base_tick,s6.tick)
        ASOF LEFT JOIN s5 ON (a.security_id,a.report_period,a.h0_tick)=(s5.security_id,s5.period,s5.base_tick)
           AND a.signal_day>=s5.tick""")
    sizes=con.sql('SELECT count(*),count(DISTINCT ord),count(DISTINCT(security_id,trade_date)),(SELECT count(*) FROM old) FROM base').fetchall()[0]
    if len(set(sizes))!=1:
        raise ValueError('baseline joins changed the candidate population')


def dependencies(factor):
    fields=[]
    def add(term,period,when):
        fields.append(f"CASE WHEN {when} THEN struct_pack(term:='{term}',part:={PERIODS[period]}) END")
    if factor in ('size','bp','ep'):
        add('market_cap','day','cap IS NULL')
    if factor!='size':
        add('main_disclosure','day','NOT timely')
    for role in SLOTS[factor]:
        term,period=ROLES[role]
        required='timely'
        if factor in ('ep','roa_ttm','parent_roe_ttm') and role in TTM:
            required+=f' AND {TTM[role]} IS NULL'
            if period!='cur':
                required+=' AND month(report_period)<>12'
        column='cash_net' if factor=='cash_profit' and role=='net0' else role
        add(term,period,f'{required} AND {column} IS NULL')
    invalid={'parent_roe_ttm':'equity<=0 OR equity_py<=0 OR equity_block OR parent_block',
             'roa_ttm':'assets<=0 OR assets_py<=0','ep':'parent_block','cash_profit':'cash_net=0',
             'leverage':'liabilities<0 OR assets<=0','revenue_yoy':'income_py=0'}
    if factor in invalid:
        add('formula_or_version_limit','cur',f'timely AND ({invalid[factor]})')
    if factor not in ('size','bp'):
        add('statement_scope','cur',"timely AND NOT general")
    return 'list_filter(['+','.join(fields)+'],lambda x: x IS NOT NULL)'


def collect_needs(con):
    arms=[f"('{f}',old_{f} IS NULL,{dependencies(f)})" for f in SLOTS]
    con.execute(f"""CREATE OR REPLACE TEMP TABLE issues AS WITH wanted AS (
        SELECT ord,security_id,stock_code,price_volume_valid,report_period,first_disclosure,signal_day,
            v.factor,CASE WHEN len(v.items)>0 THEN v.items ELSE [struct_pack(term:='scope_or_version_review',
            part:=coalesce(report_period,signal_day))] END tasks
        FROM base CROSS JOIN LATERAL (VALUES {','.join(arms)}) v(factor,needed,items)
        WHERE needed),expanded AS (SELECT *,unnest(tasks) task FROM wanted)
        SELECT ord,security_id,stock_code,price_volume_valid,report_period,first_disclosure,signal_day,factor,
        task.term term,task.part part,len(tasks)=1 one_for_factor,
        count(DISTINCT(task.term,task.part)) OVER(PARTITION BY ord)=1 one_for_eight FROM expanded""")
    # 当一个组成期同时影响 EP 和 ROE 时，“补齐八项”的证券日机会只计一次。
    con.execute("""INSERT INTO factor_batches SELECT security_id,stock_code,part,term,factor,count(*) n,
        count_if(price_volume_valid) eligible,count_if(price_volume_valid AND one_for_factor) factor_opportunity
        FROM issues GROUP BY ALL""")
    con.execute("""INSERT INTO batches SELECT security_id,stock_code,part,term,count(*) n,count_if(price_volume_valid) eligible,
        count_if(price_volume_valid AND one_for_eight) eight_opportunity FROM (
        SELECT DISTINCT security_id,stock_code,part,term,ord,price_volume_valid,one_for_eight FROM issues) GROUP BY ALL""")
    con.execute("""INSERT INTO carriers SELECT security_id,stock_code,report_period,first_disclosure,part,term,count(*) n,
        count_if(price_volume_valid) eligible FROM (SELECT DISTINCT security_id,stock_code,report_period,first_disclosure,
        part,term,ord,price_volume_valid FROM issues WHERE term IN ('profit','parent_profit','revenue')
        AND part=last_day(report_period-INTERVAL '1 year')::DATE AND first_disclosure IS NOT NULL) GROUP BY ALL""")


def plan(settings):
    r=FrozenReader(settings)
    panels=prior_releases(r)
    deps=dict(baseline=read(V4)['panel'],v5=read(V5)['panel'],previous=read(V6)['panel'],
              periods=read(V4)['periods'],engine=sha256(Path(__file__)))
    folder=settings.reports/NAME/'plan'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'2300MB'}) as con:
            bind_shared(con,r,panels)
            cols='security_id VARCHAR,stock_code VARCHAR,part DATE,term VARCHAR'
            con.execute(f'CREATE TEMP TABLE batches({cols},n BIGINT,eligible BIGINT,eight_opportunity BIGINT)')
            con.execute(f'CREATE TEMP TABLE factor_batches({cols},factor VARCHAR,n BIGINT,eligible BIGINT,factor_opportunity BIGINT)')
            con.execute('CREATE TEMP TABLE carriers(security_id VARCHAR,stock_code VARCHAR,report_period DATE,first_disclosure DATE,part DATE,term VARCHAR,n BIGINT,eligible BIGINT)')
            for m in panels[2]['months']:
                baseline(con,r,panels,m)
                collect_needs(con)
            paths={name:out/(name+'.parquet') for name in ('queue','by_factor','carrier_fields')}
            save(con,"""WITH by_key AS (SELECT security_id,stock_code,part,term,sum(n)::BIGINT affected_days,
                 sum(eligible)::BIGINT eligible_days,sum(eight_opportunity)::BIGINT eight_if_only_key FROM batches GROUP BY ALL)
                 SELECT q.*,f.factors,f.any_factor_days FROM by_key q JOIN (SELECT security_id,stock_code,part,term,
                 count(distinct factor) factors,sum(factor_opportunity)::BIGINT any_factor_days FROM factor_batches GROUP BY ALL) f
                 USING(security_id,stock_code,part,term) ORDER BY eight_if_only_key DESC,factors DESC,eligible_days DESC,security_id,part,term""",paths['queue'])
            save(con,"""SELECT security_id,stock_code,part,term,factor,sum(n)::BIGINT n,sum(eligible)::BIGINT eligible,
                 sum(factor_opportunity)::BIGINT one_key_factor_days FROM factor_batches GROUP BY ALL ORDER BY ALL""",paths['by_factor'])
            save(con,"""SELECT security_id,stock_code,report_period,first_disclosure,part,term,sum(n)::BIGINT n,
                sum(eligible)::BIGINT eligible FROM carriers GROUP BY ALL ORDER BY ALL""",paths['carrier_fields'])
            n=con.execute('SELECT count(*),count(distinct(security_id,part)) FROM read_parquet(?)',[str(paths['queue'])]).fetchall()[0]
            return paths,dict(keys=n[0],company_dates=n[1])
    with exclusive_file_lock(settings.state/'ml-coverage-v7-plan.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
