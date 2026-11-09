"""Local source definitions, native-table grain and whole-export profiles, with no outcomes."""
import re

from .csmar_library_store import dictionary, is_sector_statement, schema_key
from .csmar_source import ANN, DETAIL
from .lake import quote

CATEGORIES = dict(zip(('FI_T'+str(i) for i in range(1,12)),
                      ('偿债','披露','结构','营运','盈利和费用','现金流','风险','成长','每股','估值','股利')))
META = set('Stkcd Symbol ShortName Stknme Accper Typrep Source Indcd Indnme Indcd1 Indnme1 '
           'IfCorrect DeclareDate DataSources SubjectCode SubjectName Reptyp Sctcd Annodt Annowk '
           'Annopub Firforecdt Firchangdt Secchangdt Thirchangdt Actudt EndDate InstitutionID'.split())


def native_role(table, field):
    if table in (ANN,DETAIL):
        return 'correction_amount' if field in ('AmmoutBefore','AdjustmentAmount','AmmoutAfter') else 'event_metadata'
    if field in META:
        return 'metadata'
    if table in CATEGORIES and field.startswith('F') and field[1].isdigit():
        return 'supplier_indicator'
    return 'statement_item' if table.startswith(('FS_','FN_')) else 'reference_item'


def quoted(field):
    return '"'+field.replace('"','""')+'"'


def profile(con, table, header):
    key=schema_key(table,header)
    period='DeclareDate' if table==ANN else 'CorrectionAccouPeri' if table==DETAIL else 'Accper'
    if is_sector_statement(table):
        period = 'EndDate'
    symbol='Symbol' if table in (ANN,DETAIL) else 'Stkcd'
    n,symbols,first,last,invalid=con.execute(f"""SELECT count(*),count(distinct {symbol}),
        min(try_cast({period} AS DATE)),max(try_cast({period} AS DATE)),
        count_if(try_cast({period} AS DATE) IS NULL) FROM {table}""").fetchone()
    cols={}
    # Aggregate in small column groups; collect distributions for numeric measures only.
    for pos in range(0,len(header),14):
        expr=[]
        for field in header[pos:pos+14]:
            f=quoted(field)
            expr.append(f'count({f})')
            if native_role(table,field) in ('supplier_indicator','statement_item','correction_amount','reference_item'):
                val=f'try_cast({f} AS DOUBLE)'
                valid=f'CASE WHEN isfinite({val}) THEN {val} END'
                expr.extend([f'count({valid})',f'min({valid})',f'approx_quantile({valid},0.5)',f'max({valid})'])
        row=iter(con.execute(f"SELECT {','.join(expr)} FROM {table}").fetchone())
        for field in header[pos:pos+14]:
            count=next(row)
            stats=dict(non_null=count,missing=n-count)
            if native_role(table,field) in ('supplier_indicator','statement_item','correction_amount','reference_item'):
                numeric=next(row)
                stats.update(numeric=numeric,invalid_numeric=count-numeric,
                             minimum=next(row),median_approx=next(row),maximum=next(row))
            cols[field]=stats
    grain={}
    if key and set(key)<=set(header):
        k=','.join(map(quoted,key))
        missing=' OR '.join(quoted(c)+' IS NULL' for c in key)
        equal=' AND '.join(f't.{quoted(c)} IS NOT DISTINCT FROM d.{quoted(c)}' for c in key)
        con.execute(f'CREATE OR REPLACE TEMP TABLE dup_keys AS SELECT {k} FROM {table} GROUP BY ALL HAVING count(*)>1')
        # Compare complete source tuples, excluding ingestion locators and partition names.
        fields=','.join('t.'+quoted(c) for c in header)
        groups,extra,conflicts,repeated=con.execute(f"""WITH x AS (
            SELECT {','.join('t.'+quoted(c) for c in key)},count(*) n,count(DISTINCT ROW({fields})) v
            FROM {table} t JOIN dup_keys d ON {equal} GROUP BY ALL)
            SELECT count(*),coalesce(sum(n-1),0),count_if(v>1),coalesce(sum(n-v),0) FROM x""").fetchone()
        grain=dict(key=key,rows_missing_key=con.execute(f'SELECT count(*) FROM {table} WHERE {missing}').fetchone()[0],
                   duplicate_key_groups=groups,rows_above_one_per_key=extra,conflicting_groups=conflicts or 0,
                   identical_redundant_rows=repeated)
    enums={}
    for col in ('Typrep','Source','DataSources','Reptyp','Sctcd','IfCorrect','StateTypeCode'):
        if col in header:
            enums[col]={str(k):v for k,v in con.execute(f'SELECT {col},count(*) FROM {table} GROUP BY 1').fetchall()}
    return dict(rows=n,symbols=symbols,first=str(first) if first else None,last=str(last) if last else None,
                date_field=period,invalid_or_missing_dates=invalid,grain=grain,enums=enums,fields=cols)


def field_catalog(table,parts,raw,manual,stats,policy):
    candidates={r['id']:r for r in policy['candidates']}
    merged={}
    for part in parts.values():
        for digest in part['metadata']['des_sha256']:
            path=raw[digest]
            for f,d in dictionary(path).items():
                if f in part['metadata']['header']:
                    merged.setdefault(f,{})[digest]=d
    result=[]
    for field,versions in merged.items():
        item=next(iter(versions.values()))
        sid=f'csmar.{table}.{field}'
        spec=candidates.get(sid,{})
        text=item['definition']; name=item['name']; role=native_role(table,field)
        relevant='指标' if table in CATEGORIES else '差错' if table in (ANN,DETAIL) else '财务报表' if table.startswith('FS_') else None
        refs=[dict(pdf_sha256=h,**r) for h,p in manual.items() if relevant and relevant in p['name']
              for r in p['fields'].get(field,[])]
        print_units={r['unit'] for r in refs if r['unit']}
        unit=next(iter(print_units)) if len(print_units)==1 else 'unknown'
        media=[]
        if '最新股本' in text: media.append('latest_share_date_unverified')
        if (table=='FI_T9' and role=='supplier_indicator') or '每股' in name: media.append('share_basis_and_corporate_actions')
        if table=='FI_T10' and role=='supplier_indicator': media.extend(['price_date','capital_date_and_share_classes'])
        if table=='FI_T11' and role=='supplier_indicator': media.append('dividend_implementation_and_ex_date')
        if field.startswith(('Indcd','Indnme')):media.append('industry_vintage_unverified')
        if '市价' in text or '市值' in text or '收盘价' in text:media.append('market_price')
        if '期末实收资本' in text or ('实收资本' in text and '期末' in text):media.append('period_end_paid_in_capital')
        if '加权平均' in text or field in ('F020108','F020109'):media.append('disclosed_weighted_basis')
        if spec and spec['formula']!='hold':
            unit={'F090101B':'净利润元/期末实收资本元','F090101C':'净利润TTM元/期末实收资本元'}.get(field,'ratio')
        flags=[v for token,v in [('TTM','ttm'),('单季','single_quarter'),('同比','year_over_year'),
              ('环比','period_over_period'),('累计','cumulative'),('期末','period_end'),('期初','opening'),
              ('上年同期','prior_year_same_period')] if token in text or token in name]
        conflicts=len({(v['name'],v['definition']) for v in versions.values()})>1
        history='not_a_feature' if role not in ('supplier_indicator','statement_item') else 'snapshot_only'
        if spec:
            history='needs_reconstruction' if spec.get('hold') else 'conditional_history'
        if conflicts:history='dictionary_conflict'
        # These are search families only. Time basis and dependencies come from DES or a reviewed recipe.
        base_name=re.sub(r'(?:TTM)?[A-D0-9]+$|TTM$','',name).strip()
        family=base_name
        recipe=spec.get('formula')
        if recipe and recipe!='hold':
            if recipe.startswith('ttm'):
                flags.append('annual_or_previous_FY_plus_current_YTD_minus_prior_year_YTD')
            elif recipe.startswith('growth_yoy'):
                flags.append('prior_year_same_period')
            else:
                flags.append('closing_balance_or_YTD_as_specified_by_each_FS_input')
        accounting_scope=('FS A consolidated / B parent' if table.startswith('FS_') else
            'A consolidated or supplier single-statement fallback / B parent' if table in CATEGORIES and 'Typrep' in stats['fields'] else
            'current/prior consolidated or parent; see FN Typrep DES' if table.startswith('FN_') else
            'native disclosure scope; no implicit consolidated flag')
        average=('current and prior-year same quarter closing balance' if recipe=='ttm_mean' else
                 text if '平均' in text else 'no average denominator' if spec and recipe!='hold' else 'unconfirmed')
        # Native variants stay independently addressable, even when the source names match.
        current='source_lookup' if conflicts or role in ('metadata','event_metadata') else 'current_export_analysis'
        if current=='current_export_analysis' and unit=='unknown':
            current='current_native_value_unit_unconfirmed'
        printed_types=sorted({(r['type'],r['width'],r['scale']) for r in refs},
                             key=lambda x:(x[0],x[1],-1 if x[2] is None else x[2]))
        result.append(dict(id=sid,source_table=table,field=field,name=name,category=CATEGORIES.get(table,table),
            family=family,research_family=spec.get('family'),role=role,unit=unit,data_type='source_text',numeric_type='decimal on checked read' if
            role not in ('event_metadata','metadata') else None,printed_types=printed_types,
            source_definitions=versions,manual_refs=refs,
            formula_evidence='native_DES',formula_version=sorted(versions),period_evidence=flags or ['unconfirmed'],
            accounting_basis=accounting_scope,denominator_basis=average,
            external_dependencies=media,dependencies=spec.get('terms') or [],formula=spec.get('formula'),
            dependency_periods=spec.get('formula','unconfirmed'),source_missing_rule=text if 'NULL' in text.upper() else 'unconfirmed',
            industry_applicability='source statement and reported inputs; industrial-only inputs may be absent in financials',
            amount_evidence='supplier_export',time_evidence='snapshot_export_time_unknown',history_status=history,
            current_use=current,
            block_reason=spec.get('hold') or ('unreviewed_dependencies_or_versions' if history=='snapshot_only' else None),
            age_days=policy['max_quarter_age_days'] if history=='conditional_history' else None,coverage=stats['fields'][field]))
    return result
