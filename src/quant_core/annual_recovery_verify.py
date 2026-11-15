from .ml_complete_queue import bind_ref
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot import merged_month, numbered

KEY = 'ord,security_id,stock_code,trade_date'

TTM = ('parent_profit_ttm_cny','consolidated_profit_ttm_cny')

MONEY = (*TTM,'assets_end_cny','assets_prior_end_cny','parent_equity_end_cny','parent_equity_prior_end_cny',
         'revenue_ytd_cny','prior_revenue_ytd_cny','consolidated_profit_ytd_cny')


def reject(con, query, reason):
    if con.execute('SELECT EXISTS('+query+')').fetchall()[0][0]:
        raise ValueError(reason)


def bind_month(con,reader,base_ref,pilot_ref,new_ref):
    merged_month(con, reader, base_ref, pilot_ref)
    con.fetchall()
    numbered(con, reader, 'v9_money', reader.json(base_ref)['outputs']['financial_inputs'])
    bind_ref(con,reader,'pilot_ttm',reader.json(pilot_ref)['outputs']['profit_amount_updates'])
    out=reader.json(new_ref)['outputs']
    for name,table in [('factor_changes','patch'),('amount_changes','amount_patch'),('remaining_reasons','why_new')]:
        bind_ref(con,reader,table,out[name])
    for table in ('endpoint_revisions','roa_revisions'):
        bind_ref(con,reader,table,out[table])
        reject(con,f'SELECT 1 FROM {table} GROUP BY ord HAVING count(*)>1','Duplicate value correction')
    bind_ref(con,reader,'flag_patch',out['flag_changes'])
    reject(con,'SELECT ord FROM flag_patch GROUP BY ord HAVING count(*)>1','Duplicate loss flag')
    reject(con,f"""SELECT 1 FROM flag_patch x LEFT JOIN pilot_features f USING({KEY})
        LEFT JOIN amount_patch a ON a.ord=x.ord AND a.field='consolidated_profit_ytd_cny' AND a.role='cash_net'
        WHERE f.ord IS NULL OR f.loss_flag IS NOT NULL OR x.flag IS DISTINCT FROM 'loss_flag'
        OR x.old_value IS NOT NULL OR x.new_value IS NULL OR a.ord IS NULL OR x.new_value<>(a.new_value<0)
        OR (x.pub,x.witness,x.report_period) IS DISTINCT FROM (a.pub,a.witness,a.report_period)""",'Invalid loss flag')
    con.execute("""CREATE OR REPLACE TEMP VIEW before_money AS WITH t AS (
        SELECT ord,security_id,stock_code,trade_date,report_period,
            max(new_final) FILTER(WHERE family='parent') AS parent_ttm,
            max(new_final) FILTER(WHERE family='consolidated') AS net_ttm FROM pilot_ttm GROUP BY ALL)
        SELECT m.* REPLACE(coalesce(m.parent_profit_ttm_cny,t.parent_ttm) AS parent_profit_ttm_cny,
                coalesce(m.consolidated_profit_ttm_cny,t.net_ttm) AS consolidated_profit_ttm_cny)
        FROM v9_money m LEFT JOIN t USING(ord,security_id,stock_code,trade_date,report_period)""")
    for tag,table,source,name,cols in [('money','amount_patch','before_money','field',{k:k for k in MONEY}),
                                      ('features','patch','pilot_features','factor',FEATURE_NAMES)]:
        allowed=','.join("'"+k+"'" for k in cols)
        reject(con,f'SELECT 1 FROM {table} GROUP BY ord,{name} HAVING count(*)>1','Duplicate '+tag+' patch')
        reject(con,f"""SELECT 1 FROM {table} x LEFT JOIN {source} s USING({KEY}) WHERE s.ord IS NULL
            OR x.old_value IS NOT NULL OR NOT coalesce(isfinite(x.new_value),false)
            OR x.{name} IS NULL OR x.{name} NOT IN ({allowed})""",'Invalid '+tag+' patch')
        cases=' '.join(f"WHEN '{key}' THEN s.{col}" for key,col in cols.items())
        reject(con,f'SELECT 1 FROM {table} x JOIN {source} s USING({KEY}) WHERE CASE x.{name} {cases} END IS NOT NULL',
               'Supplement attempted to replace an existing '+tag+' value')
        pivot=','.join(f"max(new_value) FILTER(WHERE {name}='{key}') AS {col}" for key,col in cols.items())
        replace=','.join(f'coalesce(s.{col},p.{col}) AS {col}' for col in cols.values())
        extra_join=''
        if tag=='features':
            extra_join=' LEFT JOIN flag_patch z USING(ord)'
            replace+=',coalesce(s.loss_flag,z.new_value) AS loss_flag'
            extra_join+=' LEFT JOIN roa_revisions rev USING(ord)'
            replace=replace.replace('coalesce(s.consolidated_roa_ttm,p.consolidated_roa_ttm)',
                                    'coalesce(rev.new_value,s.consolidated_roa_ttm,p.consolidated_roa_ttm)')
        else:
            extra_join=' LEFT JOIN endpoint_revisions rev USING(ord)'
            replace=replace.replace('coalesce(s.assets_prior_end_cny,p.assets_prior_end_cny)',
                                    'coalesce(rev.new_value,s.assets_prior_end_cny,p.assets_prior_end_cny)')
        con.execute(f"""CREATE OR REPLACE TEMP TABLE annual_{tag} AS WITH p AS
            (SELECT ord,{pivot} FROM {table} GROUP BY ord)
            SELECT s.* REPLACE({replace}) FROM {source} s LEFT JOIN p USING(ord){extra_join} ORDER BY ord""").fetchall()
