"""V4 月度机器学习原值、独立 TTM 回退、审计三种输出。全程不读取预测标签。"""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import FACTORS,NS,POLICY,TTM_FACTORS,V3,qend
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import KEY,ORDER,save

FEATURE_NAMES={'size':'vendor_log_market_cap','bp':'ordinary_book_to_vendor_market_cap','ep':'parent_earnings_yield_ttm',
               'parent_roe_ttm':'parent_roe_ttm','revenue_yoy':'revenue_yoy','leverage':'liabilities_to_assets',
               'cash_profit':'operating_cashflow_to_abs_profit_ytd','roa_ttm':'consolidated_roa_ttm'}
PAST={'ep':'parent_ttm','parent_roe_ttm':'roe','roa_ttm':'roa'}


def ratio(num,left,right):
    return f'CASE WHEN {left}>0 AND {right}>0 THEN 2*({num})/({left}+{right}) END'


def select_amount(old,new,revision):
    # 经确认且晚于 V3 当前金额快照的更正先切换。其余已有 V3 金额保留原依据。
    return f'CASE WHEN read_current AND {revision}>=v3_tick AND {new} IS NOT NULL THEN {new} ELSE coalesce({old},CASE WHEN read_current THEN {new} END) END'


def calculate(con):
    old=','.join(f'{f} AS v3_{f}' for f in FACTORS)
    con.execute(f"""CREATE TEMP VIEW base AS SELECT {KEY},file_row_number AS original_ordinal,price_volume_valid,stage,
        trade_date::DATE signal_day,feature_available_at,report_period,report_age_days,first_disclosure,kind,
        tick v3_tick,on_time,direct_cap AS vendor_market_cap_cny,cap_batch,retrieved_at,verified_book AS book_cny,
        market_a v3_market_a,market_common v3_market_common,direct_reason,book_reason,
        CASE WHEN total_a_shares>0 AND total_shares>total_a_shares THEN 'mixed_share_classes'
             WHEN preferred_shares>0 OR preferred_flag OR stated_preferred THEN 'preferred_or_other'
             WHEN total_a_shares>0 AND total_a_shares=total_shares AND preferred_shares=0 THEN 'single_A_reference'
             ELSE 'share_scope_unknown' END share_scope_note,
        CASE WHEN isfinite(direct_cap) AND direct_cap>0 THEN direct_cap END AS usable_cap,
        parent_ttm_known AS v3_parent_amount,net_ttm v3_net_amount,
        coalesce(equity,parent_equity) v3_equity,coalesce(equity_py,previous_parent_equity) v3_equity_py,
        coalesce(asset,old_assets) v3_assets,asset_py v3_assets_py,coalesce(debt,old_debt) v3_debt,
        cfo_basis v3_ocf,loss_basis v3_net_ytd,revenue_current v3_income,revenue_previous v3_income_py,
        roa_ttm_reason,revenue_yoy_reason,leverage_reason,cash_profit_reason,parent_roe_ttm_reason,{old}
        FROM frozen""")
    current=('kind','period','tick','disclosed','through_day','parent_ttm','net_ttm','parent_route','net_route','equity',
             'equity_py','assets','assets_py','income','income_py','net0','ocf','liabilities','revised_parent','revised_net',
             'revised_equity','revised_equity_py','revised_assets','revised_assets_py','revised_ocf','revised_net0',
             'revised_income','revised_income_py','revised_liabilities','parent_four','net_four','max_component_pub')
    past=('kind','period','tick','disclosed','through_day','parent_ttm','net_ttm','roe','roa','equity','equity_py','assets','assets_py')
    joins=[];cols=[]
    for i in range(3):
        alias='h'+str(i)
        target='b.report_period' if i==0 else qend('b.report_period',i)
        joins.append(f'ASOF LEFT JOIN series {alias} ON b.security_id={alias}.security_id AND {target}={alias}.period AND b.signal_day>={alias}.tick')
        for k in current if i==0 else past:
            cols.append(f'{alias}.{k} AS {alias}_{k}')
    con.execute(f"""CREATE TEMP TABLE attached AS SELECT b.*,{','.join(cols)},p.value pair_value,p.route pair_route,
        p.pub pair_pub,p.source_a,p.value_a,p.source_b,p.value_b,p.value_a-p.value_b AS roa_source_difference
        FROM base b {' '.join(joins)} ASOF LEFT JOIN pairs p ON p.security_id=b.security_id AND p.period=b.report_period
        AND b.signal_day>p.pub""")
    con.execute(f"""CREATE TEMP VIEW formula AS SELECT *,
        coalesce(on_time AND kind='general_only',false) AS general,
        coalesce(on_time AND kind=h0_kind AND h0_disclosed<signal_day AND signal_day<=h0_through_day AND
                 h0_max_component_pub<signal_day AND kind NOT IN ('ambiguous','unknown'),false) read_current,
        ln(usable_cap) AS formula_size,book_cny/usable_cap AS formula_bp,
        CASE WHEN on_time THEN v3_parent_amount/usable_cap END formula_ep,
        coalesce(CASE WHEN general THEN {ratio('v3_parent_amount','v3_equity','v3_equity_py')} END,
                    v3_parent_roe_ttm) formula_parent_roe_ttm,
        coalesce(CASE WHEN general THEN {ratio('v3_net_amount','v3_assets','v3_assets_py')} END,v3_roa_ttm) formula_roa_ttm,
        coalesce(v3_cash_profit,CASE WHEN general THEN v3_ocf/nullif(abs(v3_net_ytd),0) END) formula_cash_profit,
        coalesce(v3_revenue_yoy,CASE WHEN general THEN (v3_income-v3_income_py)/nullif(abs(v3_income_py),0) END) formula_revenue_yoy,
        coalesce(v3_leverage,CASE WHEN general AND v3_assets>0 AND v3_debt>=0 THEN v3_debt/v3_assets END) formula_leverage
        FROM attached""")
    con.execute(f"""CREATE TEMP VIEW cash_amounts AS SELECT *,
        CASE WHEN on_time THEN {select_amount('v3_parent_amount',"CASE WHEN kind<>'insurance' OR month(report_period)=12 THEN h0_parent_ttm END",'h0_revised_parent')} END parent_amount,
        {select_amount('v3_net_amount',"CASE WHEN kind<>'insurance' OR month(report_period)=12 THEN h0_net_ttm END",'h0_revised_net')} net_amount,
        {select_amount('v3_equity','h0_equity','h0_revised_equity')} eq_end,
        {select_amount('v3_equity_py','h0_equity_py','h0_revised_equity_py')} eq_prior,
        {select_amount('v3_assets','h0_assets','h0_revised_assets')} asset_end,
        {select_amount('v3_assets_py','h0_assets_py','h0_revised_assets_py')} asset_prior,
        {select_amount('v3_net_ytd','h0_net0','h0_revised_net0')} net_ytd,
        {select_amount('v3_ocf','h0_ocf','h0_revised_ocf')} ocf_ytd,
        {select_amount('v3_debt','h0_liabilities','h0_revised_liabilities')} debt_end,
        {select_amount('v3_income','CASE WHEN general THEN h0_income END','h0_revised_income')} income_ytd,
        {select_amount('v3_income_py','CASE WHEN general THEN h0_income_py END','h0_revised_income_py')} prior_income_ytd
        FROM formula""")
    con.execute(f"""CREATE TEMP VIEW exact AS SELECT *,formula_size size,formula_bp bp,parent_amount/usable_cap ep,
        CASE WHEN read_current AND (eq_end<=0 OR eq_prior<=0) AND greatest(h0_revised_equity,h0_revised_equity_py)>=v3_tick THEN NULL
            ELSE coalesce(CASE WHEN read_current AND kind<>'insurance' THEN {ratio('parent_amount','eq_end','eq_prior')} END,
            formula_parent_roe_ttm) END parent_roe_ttm,
        CASE WHEN read_current AND (asset_end<=0 OR asset_prior<=0) AND greatest(h0_revised_assets,h0_revised_assets_py)>=v3_tick THEN NULL
            ELSE coalesce(CASE WHEN read_current AND kind<>'insurance' THEN {ratio('net_amount','asset_end','asset_prior')} END,
            formula_roa_ttm) END AS direct_roa,
        CASE WHEN read_current AND (ocf_ytd IS DISTINCT FROM v3_ocf OR net_ytd IS DISTINCT FROM v3_net_ytd)
               AND greatest(h0_revised_ocf,h0_revised_net0)>=v3_tick THEN ocf_ytd/nullif(abs(net_ytd),0)
             ELSE coalesce(formula_cash_profit,CASE WHEN read_current THEN ocf_ytd/nullif(abs(net_ytd),0) END) END cash_profit,
        CASE WHEN read_current AND (asset_end IS DISTINCT FROM v3_assets OR debt_end IS DISTINCT FROM v3_debt)
               AND greatest(h0_revised_assets,h0_revised_liabilities)>=v3_tick THEN
                  CASE WHEN asset_end>0 AND debt_end>=0 THEN debt_end/asset_end END
             ELSE coalesce(formula_leverage,CASE WHEN read_current AND asset_end>0 AND debt_end>=0 THEN debt_end/asset_end END) END leverage,
        CASE WHEN general AND read_current AND (income_ytd IS DISTINCT FROM v3_income OR prior_income_ytd IS DISTINCT FROM v3_income_py)
               AND greatest(h0_revised_income,h0_revised_income_py)>=v3_tick THEN (income_ytd-prior_income_ytd)/nullif(abs(prior_income_ytd),0)
             ELSE coalesce(formula_revenue_yoy,CASE WHEN read_current AND general THEN (income_ytd-prior_income_ytd)/nullif(abs(prior_income_ytd),0) END) END revenue_yoy,
        net_ytd<0 AS loss_flag,income_ytd-prior_income_ytd AS revenue_change_cny FROM cash_amounts""")
    con.execute("""CREATE TEMP VIEW same_period AS SELECT *,
        coalesce(direct_roa,CASE WHEN on_time AND NOT coalesce(asset_end<=0 OR asset_prior<=0,false) THEN pair_value END) roa_ttm,
        CASE WHEN direct_roa IS NULL AND on_time AND pair_value IS NOT NULL AND NOT coalesce(asset_end<=0 OR asset_prior<=0,false) THEN pair_route
            WHEN direct_roa IS NOT NULL THEN 'dated_components_or_verified_v3' END AS roa_selection FROM exact""")
    # 只在主期有缺项时找最近的完整季。不用回退绕过已知非正净资产，也不把旧财报的估值日一起回退。
    cols=[]
    for f,src in PAST.items():
        qualify=[]
        for i in (1,2):
            a=f'h{i}_'
            gate=(f"{a}kind=kind AND {a}period<report_period AND {a}disclosed<signal_day AND "
                  f"signal_day<={a}through_day AND signal_day-{a}period BETWEEN 0 AND 250 AND {a}{src} IS NOT NULL")
            if f=='ep':
                gate+=f" AND usable_cap>0 AND (kind<>'insurance' OR month({a}period)=12)"
            elif f=='parent_roe_ttm':
                gate+=" AND kind<>'insurance' AND NOT coalesce(eq_end<=0 OR eq_prior<=0,false)"
            else:
                gate+=" AND kind<>'insurance' AND NOT coalesce(asset_end<=0 OR asset_prior<=0,false)"
            qualify.append(gate)
        choose='CASE WHEN '+f+' IS NULL AND on_time THEN CASE WHEN '+qualify[0]+' THEN 1 WHEN '+qualify[1]+' THEN 2 END END'
        cols.append(choose+' AS '+f+'_offset')
    con.execute('CREATE TEMP VIEW offsets AS SELECT *,'+','.join(cols)+' FROM same_period')
    final=[]
    for f,src in PAST.items():
        for field,suffix in [(src,'back_value'),('period','back_period'),('disclosed','back_disclosed'),('tick','back_tick')]:
            denom='/usable_cap' if f=='ep' and suffix=='back_value' else ''
            final.append(f'CASE {f}_offset WHEN 1 THEN h1_{field}{denom} WHEN 2 THEN h2_{field}{denom} END AS {f}_{suffix}')
    con.execute('CREATE TEMP TABLE result AS SELECT *,'+','.join(final)+' FROM offsets')


def one_month(reader,ref,period_files,out):
    with duckdb.connect(config={'threads':3,'memory_limit':'1900MB'}) as con:
        con.read_parquet(str(reader.file(ref)),file_row_number=True).create_view('frozen')
        for name,path in period_files.items():
            bind(con,name,[path])
        calculate(con)
        paths={k:out/(k+'.parquet') for k in ('model_features','ttm_fallbacks','audit')}
        features=','.join(f'{k} AS {name}' for k,name in FEATURE_NAMES.items())
        save(con,f'SELECT {KEY},price_volume_valid,{features},loss_flag FROM result ORDER BY {ORDER}',paths['model_features'])
        back=[]
        for f in TTM_FACTORS:
            back.extend([f'{f}_back_value',f'{f}_back_period',f'{f}_back_disclosed',f'{f}_back_tick',
                         f'report_period-{f}_back_period AS {f}_lag_days',f'signal_day-{f}_back_period AS {f}_age_days',
                         f'coalesce({f},{f}_back_value) AS {f}_with_fallback'])
            amounts=['parent_ttm'] if f=='ep' else (['parent_ttm','equity','equity_py'] if f=='parent_roe_ttm'
                                                    else ['net_ttm','assets','assets_py'])
            for amount in amounts:
                back.append(f'CASE {f}_offset WHEN 1 THEN h1_{amount} WHEN 2 THEN h2_{amount} END AS {f}_back_{amount}')
        save(con,f"SELECT {KEY},report_period,{','.join(back)} FROM result ORDER BY {ORDER}",paths['ttm_fallbacks'])
        save(con,'FROM result ORDER BY '+ORDER,paths['audit'])
        check=con.sql("""SELECT count(*) n,count(DISTINCT(security_id,stock_code,trade_date)) unique_n,count_if(price_volume_valid) pool,
            count_if(vendor_market_cap_cny=0 AND size IS NOT NULL),count_if(ep IS NOT NULL AND on_time IS DISTINCT FROM true),
            count_if(ep IS NOT NULL AND ep IS DISTINCT FROM parent_amount/usable_cap),
            count_if(bp IS NOT NULL AND bp IS DISTINCT FROM book_cny/usable_cap) FROM result""").fetchall()[0]
        old_n=con.sql('SELECT count(*) FROM frozen').fetchall()[0][0]
        if check[0]!=old_n or check[0]!=check[1] or any(check[3:]):
            raise ValueError(('candidate or amount verification',check))
    return paths,dict(rows=check[0],price_volume=check[2])


def build_panel(settings,periods):
    r=FrozenReader(settings)
    parent=read(V3)['panel']
    deps=dict(previous=parent,periods=periods,policy=sha256(POLICY),engine=sha256(Path(__file__)))
    root=settings.mart/NS/'panel'/fingerprint(deps)
    outs=r.json(periods)['outputs']
    files={k:r.file(outs[name]) for k,name in [('series','periods'),('pairs','roa_pairs')]}
    months={}
    with exclusive_file_lock(settings.state/'ml-finance-v4-panel.lock'):
        for m,ref in r.json(parent)['months'].items():
            folder=root/m
            src=r.json(ref)['outputs']['characteristics']
            checkpoint(settings,r,folder,dict(**deps,month=m,input=src),lambda out:one_month(r,src,files,out))
            months[m]=file_reference(settings,folder/'manifest.json')
            if m.endswith(('06','12')):
                print('V4',m,flush=True)
        target=root/'manifest.json'
        if not target.exists():
            json_new(target,dict(kind=NS,dependencies=deps,months=months,created_at=utc_now()))
        if read(target)['months']!=months:
            raise ValueError('published monthly versions changed')
    return file_reference(settings,target)
