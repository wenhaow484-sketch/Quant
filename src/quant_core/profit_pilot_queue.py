"""Frozen pure-profit-gap selection and historical-component diagnostics.

This is diagnostic attribution. It does not bypass the V9 pieces/guards/template
admission logic or authorize new amounts for production formulas.
"""
from .ml_complete_queue import bind_ref
from .published_experiments import PublicationReader

ROLES = ('parent0', 'parent_fy', 'parent4', 'net0', 'net_fy', 'net4')
KEY = 'security_id,stock_code,trade_date,report_period'


def select_baseline(con, limit=50):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise ValueError('Invalid pilot selection limit')
    con.execute('''CREATE OR REPLACE TEMP TABLE pure_profit_days AS
        SELECT security_id,stock_code,trade_date,report_period,bool_and(price_volume_valid) price_volume_valid,
            bool_or(reason='parent_ttm_incomplete') parent_gap,
            bool_or(reason='consolidated_ttm_incomplete') net_gap
        FROM gaps WHERE disposition<>'recovered'
        GROUP BY 1,2,3,4 HAVING bool_and(reason IN ('parent_ttm_incomplete','consolidated_ttm_incomplete'))''')
    con.execute('''CREATE OR REPLACE TEMP TABLE pilot_ranking AS WITH counts AS (
        SELECT security_id,report_period,count_if(price_volume_valid)::BIGINT eligible_days,
            count(*) all_days,min(trade_date) lo,max(trade_date) hi
        FROM pure_profit_days GROUP BY 1,2 HAVING count_if(price_volume_valid)>0)
        SELECT row_number() OVER(ORDER BY eligible_days DESC,security_id,report_period) rank,* FROM counts''')
    con.execute('CREATE OR REPLACE TEMP TABLE pilot_selection AS FROM pilot_ranking WHERE rank<=?', [limit])


def historical_components(con):
    """Bind one month as financial_inputs(with ord), amount_delta, context, repair_amounts.

    Components use exact security/date/main-period keys. Repairs use the TTM
    net0 flag, distinct from the consolidated cash-profit denominator net0 flag.
    Published financial_inputs remains authoritative for final/companion amounts.
    """
    for table in ('financial_inputs', 'amount_delta', 'context', 'repair_amounts'):
        duplicate = con.execute(f'SELECT count(*)-count(DISTINCT ord) FROM {table}').fetchall()[0][0]
        duplicate_key = con.execute(f'SELECT count(*)-count(DISTINCT({KEY})) FROM {table}').fetchall()[0][0]
        if duplicate or duplicate_key:
            raise ValueError('Duplicate ordinal or security-day/main-period key in ' + table)
    fields = []
    sources = []
    for role in ROLES:
        repaired = 'ttm_net0' if role == 'net0' else role
        fields.append(f'CASE WHEN r.c_{repaired} THEN r.n_{repaired} ELSE '
                      f'coalesce(r.old_{role},d.{role},c.{role}) END AS {role}')
        sources.append(f"CASE WHEN r.c_{repaired} THEN 'v9_repair' WHEN r.old_{role} IS NOT NULL THEN 'v9_repair_old_role' "
                       f"WHEN d.{role} IS NOT NULL THEN 'v9_amount_delta' WHEN c.{role} IS NOT NULL THEN 'v9_plan_context' "
                       f"ELSE 'missing' END AS {role}_source")
    joins = ' AND '.join(f'(f.{k} IS NOT DISTINCT FROM {{alias}}.{k})' for k in KEY.split(','))
    con.execute(f'''CREATE OR REPLACE TEMP TABLE month_components AS SELECT f.*,
        p.trade_date IS NOT NULL baseline_pure_profit_day,coalesce(p.parent_gap,false) parent_gap,
        coalesce(p.net_gap,false) net_gap,{','.join(fields+sources)}
        FROM financial_inputs f JOIN pilot_selection s USING(security_id,report_period)
        LEFT JOIN pure_profit_days p ON {joins.format(alias='p')}
        LEFT JOIN amount_delta d ON {joins.format(alias='d')}
        LEFT JOIN context c ON {joins.format(alias='c')}
        LEFT JOIN repair_amounts r ON {joins.format(alias='r')}''')
    # Non-null differences are retained as diagnostics, never silently called
    # conflicting accepted evidence: delta supplementation and reviewed repair
    # are legitimate reasons for an older context amount to differ.
    comparisons = ','.join(f"('{role}',c.{role},d.{role},r.old_{role},m.{role},m.{role}_source)" for role in ROLES)
    con.execute(f'''CREATE OR REPLACE TEMP TABLE month_component_conflicts AS SELECT f.security_id,f.stock_code,
        f.trade_date,f.report_period,x.* FROM financial_inputs f JOIN month_components m USING({KEY})
        LEFT JOIN amount_delta d ON {joins.format(alias='d')} LEFT JOIN context c ON {joins.format(alias='c')}
        LEFT JOIN repair_amounts r ON {joins.format(alias='r')}
        CROSS JOIN LATERAL(VALUES {comparisons}) x(role,context_value,delta_value,repair_old,selected_value,selected_source)
        WHERE context_value IS NOT NULL AND delta_value IS NOT NULL AND context_value IS DISTINCT FROM delta_value
           OR repair_old IS NOT NULL AND delta_value IS NOT NULL AND repair_old IS DISTINCT FROM delta_value''')
    slots=[]
    for role in ROLES:
        family='parent' if role.startswith('parent') else 'consolidated'
        part='report_period' if role.endswith('0') else ("make_date(year(report_period)-1,12,31)" if role.endswith('_fy')
                                                      else "last_day(report_period-INTERVAL '1 year')")
        final='parent_profit_ttm_cny' if family=='parent' else 'consolidated_profit_ttm_cny'
        needed=f'{final} IS NULL' + (" AND month(report_period)<>12" if not role.endswith('0') else '')
        slots.append(f"('{family}','{role}',{part},{role},{role}_source,({needed}))")
    con.execute(f'''CREATE OR REPLACE TEMP TABLE month_field_diagnostics AS SELECT security_id,stock_code,
        trade_date,report_period,price_volume_valid,baseline_pure_profit_day,parent_gap,net_gap,x.*
        FROM month_components CROSS JOIN LATERAL(VALUES {','.join(slots)})
        x(family,role,part,amount,source,needed)''')


def build_queue(con, reader: PublicationReader, pins, limit=50):
    """Read hash-validated formal V9 partitions; create ranking and diagnostic tables."""
    if pins.get('published') is not True:
        raise ValueError('Pilot baseline requires published V9')
    panel=reader.json(pins['panel'])
    if panel['dependencies']['stage']!='complete':
        raise ValueError('Incomplete V9 baseline')
    months=[(month,reader.json(ref)) for month,ref in sorted(panel['months'].items())]
    reader_files=[str(reader.file(m['outputs']['gap_decisions'])) for _,m in months]
    con.read_parquet(reader_files,union_by_name=True).create_view('gaps',replace=True)
    select_baseline(con,limit)
    initialized=False
    for month,manifest in months:
        o=manifest['outputs']
        con.read_parquet(str(reader.file(o['financial_inputs'])),file_row_number=True).project(
            '* EXCLUDE(file_row_number),file_row_number AS ord').create_view('financial_inputs',replace=True)
        for table in ('amount_delta','repair_amounts'):
            bind_ref(con,reader,table,o[table])
        queue=reader.json(manifest['dependencies']['queue'])
        bind_ref(con,reader,'context',queue['outputs']['context'])
        historical_components(con)
        for dest,source in [('pilot_components','month_components'),('pilot_field_diagnostics','month_field_diagnostics'),
                            ('component_conflicts','month_component_conflicts')]:
            if not initialized:
                con.execute(f'CREATE OR REPLACE TEMP TABLE {dest} AS SELECT ? AS month_key,* FROM {source}',[month])
            else:
                con.execute(f'INSERT INTO {dest} SELECT ? AS month_key,* FROM {source}',[month])
        initialized=True
    con.execute('''CREATE OR REPLACE TEMP TABLE pilot_selected_days AS SELECT * FROM pure_profit_days
        WHERE (security_id,report_period) IN (SELECT security_id,report_period FROM pilot_selection)''')
    con.execute('''CREATE OR REPLACE TEMP TABLE pilot_missing_components AS SELECT security_id,family,part,
        count(DISTINCT(trade_date,report_period)) AS days,
        count(DISTINCT(trade_date,report_period)) FILTER(WHERE price_volume_valid) eligible_days,
        string_agg(DISTINCT role,',' ORDER BY role) roles
        FROM pilot_field_diagnostics WHERE needed AND amount IS NULL AND baseline_pure_profit_day
        GROUP BY 1,2,3''')
    return dict(panel=pins['panel'],selection_size=con.execute('SELECT count(*) FROM pilot_selection').fetchall()[0][0],
                eligible_days=con.execute('SELECT sum(eligible_days) FROM pilot_selection').fetchall()[0][0])
