"""Apply verified corrections to earlier nonmissing inputs without rewriting the previous release."""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME,CONNECT,read,bind_ref
from .ml_coverage_queue import ROLES
from .ml_disclosure_queue import RELEASE as V8,V7,month_state,shared
from .ml_disclosure_evidence import public_rows
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import save

AMOUNTS={'assets':'assets_end_cny','assets_py':'assets_prior_end_cny','equity':'parent_equity_end_cny',
    'equity_py':'parent_equity_prior_end_cny','liabilities':'liabilities_end_cny','book':'ordinary_book_cny',
    'income':'revenue_ytd_cny','income_py':'prior_revenue_ytd_cny','ocf':'operating_cashflow_ytd_cny',
    'net0':'consolidated_profit_ytd_cny'}
P_AND_L={'parent_final':'parent_profit_ttm_cny','net_final':'consolidated_profit_ttm_cny'}
DEPENDENCIES={'bp':('book',),'ep':('parent_final',),'parent_roe_ttm':('parent_final','equity','equity_py'),
    'roa_ttm':('net_final','assets','assets_py'),'cash_profit':('ocf','net0'),
    'leverage':('assets','liabilities'),'revenue_yoy':('income','income_py')}
FORMULAS={'bp':'book/nullif(cap,0)','ep':'parent_final/nullif(cap,0)',
    'parent_roe_ttm':'CASE WHEN equity>0 AND equity_py>0 THEN 2*parent_final/(equity+equity_py) END',
    'roa_ttm':'CASE WHEN assets>0 AND assets_py>0 THEN 2*net_final/(assets+assets_py) END',
    'leverage':'CASE WHEN assets>0 AND liabilities>=0 THEN liabilities/assets END',
    'cash_profit':'ocf/nullif(abs(net0),0)','revenue_yoy':'(income-income_py)/nullif(abs(income_py),0)'}
PROFIT_ROLES=('parent0','parent4','parent_fy','net0','net4','net_fy')
ACTION=('original_and_same_day_supplier','future_parent_in_ordinary_book_bridge')


def evidence_review(settings,pins):
    """Keep exact verified dates and all rejected or unprinted comparisons locally."""
    from . import ml_complete_independent as independent
    from . import ml_complete_field_repairs as issuer
    from . import ml_complete_original_book as original_book
    r=PublicationReader(settings)
    deps=dict(v8=pins['baseline'],queue=pins['plan'],filings=pins['filings'],local_panel=pins['local_panel'],
        engine=sha256(Path(__file__)),audit=sha256(Path(independent.__file__)),issuer=sha256(Path(issuer.__file__)),
        book_source=sha256(Path(original_book.__file__)))
    root=settings.reports/NAME/'original_value_review'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            docs=independent.verified_future_rows(con,r,pins)
            original_book.confirm_original_books(con,r,pins)
            book_audit=out/'original_book_review.parquet'
            save(con,'FROM original_book_review ORDER BY ALL',book_audit)
            checks=out/'cross_source.parquet'
            save(con,'FROM future_review ORDER BY security_id,trade_date,role',checks)
            documents=out/'documents.json'
            json_new(documents,docs)
            direct=list(issuer.confirmed_balance_repair_intervals(settings,pins))
            public_rows(con,direct,'signed',dict(sid='VARCHAR',part='DATE',pub='DATE',last_day='DATE',term='VARCHAR',
                amt='DECIMAL(32,2)',replaced_amount='DECIMAL(32,2)',witness='VARCHAR',route='VARCHAR'))
            signed=out/'confirmed.parquet';save(con,'FROM signed ORDER BY sid,part,term,pub',signed)
            return {'audit':checks,'confirmed':signed,'documents':documents,'original_book_review':book_audit},dict(candidate_days=con.execute(
                'SELECT count(DISTINCT(security_id,trade_date)) FROM future_review').fetchone()[0],issuer_intervals=len(direct))
    with exclusive_file_lock(settings.state/(NAME+'-existing-values.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')


def shape_corrections(con):
    """Collapse an independent and a direct official witness only if their verified values agree."""
    con.execute("""CREATE OR REPLACE TEMP TABLE changes AS SELECT ord,role,min(old_cny) old_cny,
        CASE WHEN count(DISTINCT new_cny)=1 THEN min(new_cny) END new_cny,
        string_agg(DISTINCT witness,'|' ORDER BY witness) witness,max(pub) pub,min(cutoff) cutoff
        FROM candidate_changes GROUP BY 1,2""")
    n=con.execute("""SELECT count(*) FROM (SELECT ord,role FROM candidate_changes GROUP BY 1,2
        HAVING count(DISTINCT old_cny)>1 OR count(DISTINCT new_cny)>1)""").fetchone()[0]
    if n:raise ValueError('Competing accepted same-day repair values')


def project_month(con,r,month,before_ref,stage_ref,out):
    from .ml_complete_coverage_stats import coverage_rows
    from .ml_complete_independent import check_repair_fallbacks
    stage=r.json(stage_ref)
    for short,part in [('stage',stage),('before',r.json(before_ref))]:
        for f,alias in [('model_features','features'),('financial_inputs','inputs')]:
            con.read_parquet(str(r.file(part['outputs'][f])),file_row_number=True).create_view(short+'_'+alias,replace=True)
    for name in ('parent_amounts','ttm_fallbacks'):
        con.read_parquet(str(r.file(stage['outputs'][name])),file_row_number=True).create_view('stage_'+name,replace=True)
    check_repair_fallbacks(con)
    for name in ('amount_delta','gap_decisions','queue_outcomes'):
        bind_ref(con,r,'stage_'+name,stage['outputs'][name])
    # The date selected by the independent screen is the exact historic security-day.
    # The old amount must still be present in the V9 pre-repair inputs and be an exact cent match.
    fields={**AMOUNTS,**P_AND_L}
    direct=','.join(f"('{role}','{ROLES[role][0]}',"+(
        "last_day(i.report_period-INTERVAL '1 year')" if ROLES[role][1]=='py' else 'i.report_period')+
        f",i.{col})" for role,col in AMOUNTS.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE slots9 AS SELECT i.file_row_number ord,i.security_id,i.stock_code,i.trade_date,
        i.report_period,i.first_disclosure,i.kind,x.role,x.term,x.part,x.amt FROM stage_inputs i
        CROSS JOIN LATERAL(VALUES {direct}) x(role,term,part,amt) WHERE x.amt IS NOT NULL""")
    con.execute("""CREATE OR REPLACE TEMP TABLE candidate_changes AS
        SELECT s.ord,s.role,t.old_amount::DECIMAL(32,2) old_cny,t.verified_amount::DECIMAL(32,2) new_cny,
            t.public_day::DATE pub,t.valid_through::DATE cutoff,
            concat_ws('|',t.field_proof,t.book_proof,t.edition,t.future_edition,t.url) witness
        FROM slots9 s JOIN independent9 t ON (t.security_id,t.trade_date,t.report_period,t.part,t.role)=
            (s.security_id,s.trade_date,s.report_period,s.part,s.role)
        WHERE t.decision IN ('original_and_same_day_supplier','future_parent_in_ordinary_book_bridge')
          AND t.old_amount::DECIMAL(32,2)=s.amt::DECIMAL(32,2) AND t.public_day<s.trade_date::DATE
          AND t.valid_through>=s.trade_date::DATE AND t.old_amount IS DISTINCT FROM t.verified_amount
        UNION ALL SELECT s.ord,s.role,t.replaced_amount,t.amt,t.pub,t.last_day,t.witness
            FROM slots9 s JOIN signed9 t ON (s.security_id,s.part,s.term)=(t.sid,t.part,t.term)
            AND s.report_period=t.part AND t.pub<s.trade_date::DATE AND t.last_day>=s.trade_date::DATE
            AND s.first_disclosure<s.trade_date::DATE AND s.trade_date::DATE-s.report_period BETWEEN 0 AND 250
            WHERE s.amt::DECIMAL(32,2)=t.replaced_amount""")
    # Financial TTM components may be hidden behind a valid older output column.
    # Materialize their actual frozen V8 state before applying a subtraction/replacement.
    con.execute("""CREATE OR REPLACE TEMP TABLE repair_families AS SELECT DISTINCT i.file_row_number ord,e.role
        FROM stage_inputs i JOIN independent9 e ON (e.security_id,e.trade_date,e.report_period)=(i.security_id,i.trade_date,i.report_period)
        WHERE e.role IN ('parent0','parent4','parent_fy','ttm_net0','net4','net_fy')
          AND e.decision IN ('original_and_same_day_supplier','future_parent_in_ordinary_book_bridge')
          AND (e.old_amount IS DISTINCT FROM e.verified_amount)
        UNION SELECT ord,role FROM candidate_changes WHERE role IN ('net0','parent0')""")
    money_cols=','.join(f'coalesce(d.{k},z.{k},sc.{k}) AS {k}' for k in PROFIT_ROLES)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE period_money AS SELECT i.file_row_number ord,i.report_period,{money_cols}
        FROM stage_inputs i JOIN scored sc ON sc.ord=i.file_row_number AND sc.report_period=i.report_period
        LEFT JOIN origd8 z USING(ord) LEFT JOIN stage_amount_delta d USING(ord)
        WHERE EXISTS(SELECT 1 FROM repair_families rf WHERE rf.ord=i.file_row_number)""")
    roles=','.join(f"('{k}',p.{k})" for k in PROFIT_ROLES)
    con.execute(f"""INSERT INTO candidate_changes SELECT p.ord,e.role,e.old_amount,e.verified_amount,
        e.public_day,e.valid_through,concat_ws('|',e.field_proof,e.edition,e.future_edition,e.url) FROM period_money p
        CROSS JOIN LATERAL (VALUES {roles}) z(role,amt) JOIN stage_inputs i ON p.ord=i.file_row_number
        JOIN independent9 e ON (e.security_id,e.trade_date,e.report_period)=(i.security_id,i.trade_date,p.report_period)
        AND e.role=CASE WHEN z.role='net0' THEN 'ttm_net0' ELSE z.role END
        WHERE e.decision='original_and_same_day_supplier' AND e.public_day<i.trade_date::DATE AND e.valid_through>=i.trade_date::DATE
        AND z.amt::DECIMAL(32,2)=e.old_amount AND e.old_amount IS DISTINCT FROM e.verified_amount""")
    # Cash profit and consolidated TTM share net0 only if both original inputs match the reviewed amount.
    con.execute("""INSERT INTO candidate_changes SELECT d.ord,'ttm_net0',d.old_cny,d.new_cny,d.pub,d.cutoff,d.witness
        FROM candidate_changes d JOIN period_money p USING(ord) WHERE d.role='net0' AND p.net0::DECIMAL(32,2)=d.old_cny""")
    shape_corrections(con)
    piv=','.join(f"max(new_cny) FILTER(WHERE role='{k}')::DOUBLE n_{k},bool_or(role='{k}') c_{k}" for k in [*ROLES,'ttm_net0'])
    amount_cols=','.join(f'CASE WHEN p.c_{k} THEN p.n_{k} ELSE i.{v} END AS {k}' for k,v in AMOUNTS.items())
    previous_profit=','.join('pm.'+k+' AS old_'+k for k in PROFIT_ROLES)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE impact AS WITH p AS(SELECT ord,{piv} FROM changes GROUP BY 1)
        SELECT p.*,i.security_id,i.stock_code,i.trade_date,i.report_period,i.first_disclosure,i.kind,
        i.vendor_positive_market_cap_cny cap,{amount_cols},i.parent_profit_ttm_cny parent_old,
        i.consolidated_profit_ttm_cny net_old,{previous_profit} FROM p JOIN stage_inputs i
        ON i.file_row_number=p.ord LEFT JOIN period_money pm ON pm.ord=p.ord""")
    expr=[]
    for prefix in ('parent','net'):
        ids=[prefix+'0',prefix+'_fy',prefix+'4']
        old=[f'old_{k}' for k in ids]
        if prefix=='net':ids[0]='ttm_net0'
        new=[f'CASE WHEN c_{k} THEN n_{k} ELSE {previous} END' for k,previous in zip(ids,old)]
        changed=f"(c_{ids[0]} OR month(report_period)<>12 AND (c_{ids[1]} OR c_{ids[2]}))"
        # Only when the original components reproduce the populated TTM do their changes propagate.
        # Otherwise its corrected value cannot be known; make the dependent features explicitly missing.
        original=f"CASE WHEN month(report_period)=12 THEN {old[0]} ELSE {old[0]}+{old[1]}-{old[2]} END"
        updated=f"CASE WHEN month(report_period)=12 THEN {new[0]} ELSE {new[0]}+({new[1]})-({new[2]}) END"
        expr.extend([f'{changed} AS c_{prefix}_final',
            f'CASE WHEN {changed} THEN CASE WHEN {prefix}_old::DECIMAL(32,2)=({original})::DECIMAL(32,2) THEN {updated} END '
            f'ELSE {prefix}_old END AS {prefix}_final'])
    con.execute('CREATE OR REPLACE TEMP TABLE money_repaired AS SELECT *,'+','.join(expr)+' FROM impact')
    final_cols=[]
    for k,parts in DEPENDENCIES.items():
        changed=' OR '.join('m.c_'+term for term in parts)
        col=FEATURE_NAMES[k]
        # The existing feature's admissibility is preserved when only its input is repaired.
        # A missing or nonpositive required denominator can cause an explicitly documented exit.
        final_cols.append(f'CASE WHEN f.{col} IS NOT NULL AND ({changed}) THEN ({FORMULAS[k]}) ELSE f.{col} END AS {col}')
    con.execute(f"""CREATE OR REPLACE TEMP VIEW corrected_features AS SELECT f.* REPLACE({','.join(final_cols)},
        CASE WHEN m.c_net0 THEN m.net0<0 ELSE f.loss_flag END AS loss_flag)
        FROM stage_features f LEFT JOIN money_repaired m ON m.ord=f.file_row_number""")
    baseout=stage['outputs']
    paths={k:r.file(v) for k,v in baseout.items()}
    paths.update({k:out/(k+'.parquet') for k in ['model_features','financial_inputs','parent_amounts','ttm_fallbacks',
                'fixes','feature_changes','gap_decisions','gap_days','repair_amounts']})
    save(con,'FROM money_repaired ORDER BY ord',paths['repair_amounts'])
    save(con,'SELECT * EXCLUDE(file_row_number) FROM corrected_features ORDER BY file_row_number',paths['model_features'])
    bindexpr=','.join(f'CASE WHEN m.c_{k} THEN m.{k} ELSE f.{v} END AS {v}' for k,v in fields.items())
    save(con,f"""SELECT f.* EXCLUDE(file_row_number) REPLACE({bindexpr}) FROM stage_inputs f LEFT JOIN money_repaired m
        ON m.ord=f.file_row_number ORDER BY f.file_row_number""",paths['financial_inputs'])
    save(con,"""SELECT f.* EXCLUDE(file_row_number) REPLACE(
        CASE WHEN m.c_parent_final THEN m.parent_final ELSE f.parent_profit_ttm_cny END AS parent_profit_ttm_cny,
        CASE WHEN m.c_parent_final THEN 'v9_historical_field_repair' ELSE f.source END AS source)
        FROM stage_parent_amounts f LEFT JOIN money_repaired m ON m.ord=f.file_row_number ORDER BY f.file_row_number""",paths['parent_amounts'])
    changes=','.join(f"('{k}',f.{v},g.{v},b.{v})" for k,v in FEATURE_NAMES.items())
    con.execute(f"""CREATE OR REPLACE TEMP TABLE feature_changes AS SELECT m.ord,m.security_id,m.stock_code,m.trade_date,m.report_period,
        f.price_volume_valid,v.factor,v.old,v.new,v.baseline FROM money_repaired m JOIN stage_features f ON f.file_row_number=m.ord
        JOIN corrected_features g ON g.file_row_number=m.ord JOIN before_features b ON b.file_row_number=m.ord
        CROSS JOIN LATERAL(VALUES {changes}) v(factor,old,new,baseline) WHERE v.old IS DISTINCT FROM v.new""")
    save(con,'FROM feature_changes ORDER BY ord,factor',paths['feature_changes'])
    save(con,"""SELECT c.*,m.security_id,m.stock_code,m.trade_date,m.report_period FROM changes c JOIN impact m USING(ord)
        ORDER BY ord,role""",paths['fixes'])
    repl=[]
    for k in ('ep','parent_roe_ttm','roa_ttm'):
        # Current-value corrections must also reach the optional fallback reader's with_fallback column.
        col=FEATURE_NAMES[k]
        repl.append(f'coalesce(f.{col},b.{k}_back_value) AS {k}_with_fallback')
    save(con,'SELECT b.* EXCLUDE(file_row_number) REPLACE('+','.join(repl)+') FROM stage_ttm_fallbacks b JOIN corrected_features f '
         'USING(file_row_number) ORDER BY b.file_row_number',paths['ttm_fallbacks'])
    base_mask='+'.join(f'CASE WHEN isfinite(f.{col}) THEN 0 ELSE {1<<i} END' for i,col in enumerate(FEATURE_NAMES.values()))
    con.execute("""CREATE OR REPLACE TEMP VIEW exits AS SELECT x.*,
        CASE WHEN x.factor='parent_roe_ttm' AND (m.equity<=0 OR m.equity_py<=0) THEN 'nonpositive_equity'
             WHEN x.factor='roa_ttm' AND (m.assets<=0 OR m.assets_py<=0) THEN 'nonpositive_assets'
             WHEN x.factor='leverage' AND m.assets<=0 THEN 'nonpositive_assets'
             WHEN x.factor='leverage' AND m.liabilities<0 THEN 'negative_liabilities'
             WHEN x.factor='cash_profit' AND m.net0=0 THEN 'zero_profit'
             WHEN x.factor='revenue_yoy' AND m.income_py=0 THEN 'zero_revenue_base'
             ELSE 'old_input_version_unresolved' END reason,
        CASE WHEN reason IN ('old_input_version_unresolved','negative_liabilities') THEN 'evidence_unresolved' ELSE 'formula_undefined' END disposition
        FROM feature_changes x JOIN money_repaired m USING(ord) WHERE x.new IS NULL""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE final_gaps AS SELECT g.* REPLACE(
        coalesce(x.reason,g.reason) AS reason, coalesce(x.disposition,g.disposition) AS disposition)
        FROM stage_gap_decisions g LEFT JOIN exits x USING(ord,factor)
        UNION ALL SELECT x.ord,f.security_id,f.stock_code,f.trade_date,i.report_period,i.first_disclosure,{base_mask},
            f.price_volume_valid,x.factor,x.reason,x.disposition,NULL::VARCHAR
        FROM exits x JOIN before_features f ON f.file_row_number=x.ord JOIN stage_inputs i USING(file_row_number)
        WHERE x.baseline IS NOT NULL""")
    save(con,'FROM final_gaps ORDER BY ord,factor',paths['gap_decisions'])
    save(con,"""SELECT trade_date,factor,reason,disposition,count(*) n,count_if(price_volume_valid)::BIGINT eligible
        FROM final_gaps GROUP BY ALL ORDER BY ALL""",paths['gap_days'])
    # The first-pass list describes original V8 nulls only. Its historic processing ledger stays attached;
    # final_gaps and feature_changes separately cover subsequent exits from an already-populated feature.
    cov=coverage_rows(con,before='before_features',after='corrected_features')
    return paths,dict(rows=stage['statistics']['rows'],price_volume=stage['statistics']['price_volume'],coverage=cov,
        repair_inputs=con.execute('SELECT count(*) FROM changes').fetchone()[0],
        changed_factor_cells=con.execute('SELECT count(*) FROM feature_changes').fetchone()[0])


def apply_repairs(settings,pins):
    r=PublicationReader(settings)
    stage=r.json(pins['reconstructed_panel']); before=r.json(pins['baseline'])
    ev=r.json(pins['old_value_review'])
    deps={**stage['dependencies'],'pre_repair':pins['reconstructed_panel'],'original_value_review':pins['old_value_review'],
        'repair_engine':sha256(Path(__file__)),'coverage_engine':sha256(Path(__file__).with_name('ml_complete_coverage_stats.py'))}
    root=settings.mart/NAME/'adjusted_panel'/fingerprint(deps)
    with exclusive_file_lock(settings.state/(NAME+'-adjusted-panel.lock')),duckdb.connect(config=CONNECT) as con:
        bind_ref(con,r,'independent9',ev['outputs']['audit'])
        bind_ref(con,r,'signed9',ev['outputs']['confirmed'])
        panels=shared(con,r,read(V7)); v7=r.json(read(V7)['panel']);months={}
        for month,stage_ref in sorted(stage['months'].items()):
            old=before['months'][month];q=r.json(stage_ref)['dependencies']['queue']
            def produce(out):
                month_state(con,r,panels,month,v7['months'][month]);con.fetchall()
                bind_ref(con,r,'origd8',r.json(old)['outputs']['delta'])
                return project_month(con,r,month,old,stage_ref,out)
            p=root/month
            checkpoint(settings,r,p,dict(run=fingerprint(deps),month=month,previous=old,queue=q,stage=stage_ref),produce)
            months[month]=file_reference(settings,p/'manifest.json')
        path=root/'manifest.json';manifest=dict(kind=NAME,dependencies=deps,months=months)
        if not path.exists():json_new(path,manifest)
        if read(path)!=manifest:raise ValueError('Existing panel repair manifest mismatch')
    return file_reference(settings,path)
