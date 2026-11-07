"""按事前固定的公司事件包权重评价质量。质量程序不打开收益、预测或账户。"""
from collections import Counter, defaultdict
import math
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .financial_exploration import FIELDS, PLAN, inputs
from .financial_exploration_checks import check_replay
from .financial_exploration_dataset import process_day
from .financial_factors import FinancialState
from .financial_filing_subjects import read
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference


def weighted_rates(rows):
    weights=defaultdict(float)
    for r in rows:
        weights[r['security_id']]+=r['weight']
    total=sum(weights.values())
    effective=total**2/sum(x*x for x in weights.values())
    result=dict(packages=len(rows),issuers=len(weights),frame_units=total,kish_issuer_n=effective)
    for key in ('judgeable','amount_error','material','omitted','timing','missing_field','unknown','unchanged_absent'):
        p=sum(r['weight'] for r in rows if r[key])/total
        z=1.95996398454
        den=1+z*z/effective
        middle=(p+z*z/(2*effective))/den
        margin=z*math.sqrt(p*(1-p)/effective+z*z/(4*effective**2))/den
        result[key]=dict(n=sum(bool(r[key]) for r in rows),weighted=p,low=max(0,middle-margin),high=min(1,middle+margin))
    result['material_identification_bounds']=[result['material']['weighted'],
        sum(r['weight'] for r in rows if r['unknown'] or r['material'])/total]
    return result


def quality_decision(arms,gate,early,repeated):
    reasons=[]
    for arm in ('forward','reverse'):
        r=arms[arm]
        if r['judgeable']['weighted']<gate['min_judgeable_weighted_each_direction']:
            reasons.append(arm+'_insufficient_judgeable')
        if r['material']['high']>gate['max_confirmed_material_error_upper_95']:
            reasons.append(arm+'_material_error_upper_bound')
    if arms['reverse']['omitted']['high']>gate['max_omitted_first_or_changed_upper_95']:
        reasons.append('reverse_omission_upper_bound')
    if early>gate['unresolved_critical_early_value']:
        reasons.append('critical_early_value')
    for name,count in sorted(repeated.items()):
        if count>=gate['repeat_systematic_issuers']:
            reasons.append('repeated_'+name)
    return dict(status='blocked' if reasons else 'eligible_for_frozen_exploration',reasons=reasons)


def adjudicate(package, second_reads, history, spec):
    p=package['package']
    flags=set(package['review']['flags'])
    issues=flags & {'directory_incomplete','issuer_unconfirmed','issuer_code_conflict','correction_scope_unresolved',
        'core_fields_not_all_parsed','invalid_pdf_response','unverified_directory_date_or_url',
        'no_comparable_original','supplier_date_without_linked_original','no_report_in_directory_window'}
    issues.update(package['directory_failures'])
    issues.update(d['status'] for d in package['documents'] if d['status']!='read')
    observations=[]
    for d in package['review']['details']:
        status=d['status']
        dimension=None
        if not spec['first_period']<=d['period']<=spec['last_period']:
            status='outside_archive_period'
        elif status=='matched':
            pass
        elif status in ('amount_difference','supplier_conflict','supplier_missing_field') or status.startswith('omitted_'):
            key=(p['package_id'],d['pdf_sha256'],d['page'],d['period'],d['field'],d['column'],d['day'])
            if second_reads[key]!='matched_original':
                status='second_engine_'+second_reads[key]
            elif status=='amount_difference':
                dimension='amount_error'
            elif status=='supplier_conflict':
                dimension='version_conflict'
            elif status=='supplier_missing_field':
                dimension='missing_field'
            else:
                seq=history.get((p['security_id'],d['period']),[])
                prior=[r for r in seq if r['day']<d['day']]
                old={r[d['field']] for r in prior if r['day']==prior[-1]['day']} if prior else set()
                later=[r['day'] for r in seq if r['day']>d['day'] and r[d['field']] is not None
                       and abs(r[d['field']]-d['original_cny'])<=.011]
                if old and None not in old and all(abs(x-d['original_cny'])<=.011 for x in old):
                    dimension='unchanged_absent'
                elif later:
                    dimension='timing'
                    d=d | dict(first_later_equal=min(later))
                elif d['column']=='current' or len(old)==1 and None not in old:
                    dimension='omitted'
                else:
                    status='omitted_comparison_unknown_history'
        observations.append(d | dict(adjudicated=status,error_dimension=dimension))
    applicable=[d for d in observations if d['adjudicated']!='outside_archive_period']
    unknown_cells=any(d['adjudicated']!='matched' and not d['error_dimension'] for d in applicable)
    errors={d['error_dimension'] for d in applicable if d['error_dimension']}
    unresolved=bool(issues or unknown_cells or not applicable)
    known_error=bool(errors)
    outcome='confirmed_error' if known_error else 'undetermined' if unresolved else 'matched'
    # 有一项错误已即可判断“是否至少一项错误”；其余未定位列仍进入风险上界。
    row=p | dict(judgeable=outcome!='undetermined',unknown=unresolved,outcome=outcome,
        material=bool(errors-{'unchanged_absent'}),lower_level_flags=sorted(flags),
        issues=sorted(issues | {d['adjudicated'] for d in applicable if d['adjudicated']!='matched' and not d['error_dimension']}),
        cells=len(applicable),further_review=bool(unresolved or known_error))
    for kind in ('amount_error','omitted','timing','missing_field','unchanged_absent','version_conflict'):
        row[kind]=kind in errors
    return row,observations


ROW_COLUMNS='''security_id,report_period,day,field,native_value,supplier_versions IS NOT NULL,
    bad_date,balance_ok,same_day_conflict,partial,supported,field_guard,strict_status,strict_value,strict_proof'''


def boundary_pressure(con,reader,release):
    official=reader.json(release['acceptance'])['original_cell_boundaries']
    amounts={(c['symbol'],c['quarter'],c['field'],c['day']):float(c['amount_cny'])
             for c in reader.json(release['audited_filing_cells'])['original_cells']}
    out=[]
    for b in official:
        code,q,f,day=(b[k] for k in ('symbol','period','field','day'))
        sid=con.execute('SELECT security_id FROM meta WHERE stock_code=?',[code]).fetchone()[0]
        rows=con.execute('SELECT '+ROW_COLUMNS+' FROM facts WHERE security_id=? AND report_period=? AND field=? '
                         'AND day<=? ORDER BY day',[sid,q,f,day]).fetchall()
        period=pd.Period(q,freq='Q')
        states={k:FinancialState(fields=FIELDS) for k in ('supplier','tiered')}
        old=None
        earlier_values=[]
        for r in rows:
            if r[2].isoformat()==day:
                old=states['tiered'].periods.get(period,{}).get(f)
            process_day(states,[r],{q:period})
            if r[2].isoformat()<day:
                prior=states['supplier'].periods[period].get(f)
                if isinstance(prior,tuple):
                    earlier_values.append(prior[0])
        actual=states['tiered'].periods.get(period,{}).get(f)
        expected=amounts[code,q,f,day]
        if not (rows and rows[-1][2].isoformat()==day and isinstance(actual,tuple) and actual[0]==expected
                and actual[1]['tier']=='filing_verified'):
            raise ValueError('冻结原页未重现 '+code+' '+q+' '+day)
        if b['event']=='unchanged_comparative' and (not isinstance(old,tuple) or old!=actual):
            raise ValueError('同值重列改变原来源')
        is_new=b['event'] in ('first','restated_comparative','corrected_report')
        out.append(dict(symbol=code,period=q,field=f,event=b['event'],day=day,original_page=b['page'],
                        original_sha256=b['pdf_sha256'],after_matches=True,
                        early_equal=bool(is_new and (expected in earlier_values or isinstance(old,tuple) and old[0]==expected))))
    return out


def pressure_examples(con, seed):
    # 每种压力情形在匹配该条件的行中取固定哈希最小的三项，无原公告的只称结构观察。
    kinds={'same_day_conflict':'same_day_conflict','same_day_versions':'len(supplier_versions)>1',
        'filing_same_day_conflict':"field_guard='same_day_field_conflict'",'negative_profit':"field='net_profit' AND native_value<0",
        'delisted':'m.delisted_aux','unrecognized_statement':'NOT supported AND native_value IS NOT NULL',
        'issuer_scope_conflict':"field_guard IN ('issuer_code_conflict','issuer_unconfirmed','prior_basis_issuer_unconfirmed')",
        'revised_basis_unconfirmed':"field_guard='incomparable_revision_basis'",
        'disclosure_period_gap':"day>(last_day(make_date(left(report_period,4)::INT,right(report_period,1)::INT*3,1))+365)",
        'turnaround':"field='net_profit' AND prior_year_profit<0 AND native_value>0",
        'turned_to_loss':"field='net_profit' AND prior_year_profit>0 AND native_value<0"}
    # 转亏/扭亏只比较各自首次披露的同期累计，未核实报表的项目仍不赋公告等级。
    con.execute("""CREATE TEMP TABLE first_profit AS SELECT security_id,report_period,native_value,day FROM facts
        WHERE field='net_profit' AND native_value IS NOT NULL QUALIFY row_number() OVER
        (PARTITION BY security_id,report_period ORDER BY day)=1""")
    results={}
    for kind,cond in kinds.items():
        result=con.execute("""WITH base AS (SELECT f.*,p.native_value AS prior_year_profit FROM facts f
            LEFT JOIN first_profit p ON p.security_id=f.security_id AND p.report_period=
              (left(f.report_period,4)::INT-1)::VARCHAR||right(f.report_period,2) AND p.day<f.day)
            SELECT b.security_id,b.report_period,b.field,b.day::VARCHAR AS day FROM base b LEFT JOIN meta m USING(stock_code)
            WHERE """+cond+""" ORDER BY sha256(concat_ws('|',?,b.security_id,b.report_period,b.field,b.day)) LIMIT 3""",
            [seed]).df()
        results[kind]=result.to_dict('records')
    return results


def quality_totals(con):
    return con.execute("""SELECT field,count(*) AS field_days,count(distinct security_id) AS issuers,
        count(*) FILTER(WHERE native_value IS NOT NULL) AS populated,
        count(*) FILTER(WHERE same_day_conflict) AS conflicts,count(*) FILTER(WHERE finding IS NOT NULL) AS sampled_holds,
        count(*) FILTER(WHERE supported AND coalesce(field_guard,'')='' AND NOT bad_date AND NOT same_day_conflict
            AND isfinite(native_value) AND (field<>'total_assets' OR balance_ok)
            AND (strict_status IS DISTINCT FROM 'valid' OR abs(native_value-strict_value)<=0.011)) AS admitted_supplier_field_days,
        count(*) FILTER(WHERE strict_status='valid') AS strict_field_days
        FROM facts GROUP BY field ORDER BY field""").df().to_dict('records')


def assess(settings,dataset_path,audit_path,pages_path):
    spec,release,reader,_,parts,_,_=inputs(settings)
    mart=read(dataset_path)
    core=reader.json(mart['dependencies']['core'])
    audit=read(audit_path)
    frame=reader.json(core['dependencies']['frame'])
    pages=read(pages_path)
    audit_ref=file_reference(settings,audit_path)
    if (core['dependencies']['audit']!=audit_ref or audit['dependencies']['frame']!=core['dependencies']['frame']
            or pages['dependencies']['audit']!=audit_ref or core['dependencies']['policy']!=sha256(PLAN)):
        raise ValueError('抽样、原件复核与数据不属于同一发布')
    deps=dict(dataset=file_reference(settings,dataset_path),audit=audit_ref,pages=file_reference(settings,pages_path),
              implementation=sha256(__file__),checks=sha256(Path(__file__).with_name('financial_exploration_checks.py')),
              model_adapter=sha256(Path(__file__).with_name('financial_exploration_experiment.py')),protocol=sha256(PLAN))
    root=settings.reports/'financial_exploration_quality_v1'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            for ref in read(dest)['outputs'].values():
                reader.file(ref)
            return dest
        with duckdb.connect(config={'threads':2,'memory_limit':'3GB'}) as con:
            con.read_parquet(str(reader.file(core['outputs']['field_events']))).create_view('facts')
            con.read_parquet(str(reader.file(frame['outputs']['issuer_metadata']))).create_view('meta')
            sample=con.read_parquet(str(reader.file(frame['outputs']['sample']))).df().set_index('package_id')
            counts=quality_totals(con)
            boundaries=boundary_pressure(con,reader,release)
            stress=pressure_examples(con,spec['sample']['pressure_seed'])
            replay=check_replay(con,reader,core,mart,release,parts,spec,audit)
            history=con.execute("SELECT security_id,report_period,announced_on::DATE::VARCHAR AS day,"+
                ','.join(FIELDS)+' FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?)) ORDER BY 1,2,3',
                [parts,sorted(set(sample.security_id))]).df()
            hist={k:g.astype(object).where(g.notna(),None).to_dict('records') for k,g in history.groupby(['security_id','report_period'])}
        keys=('package_id','pdf_sha256','page','period','field','column','day')
        second={tuple(d[k] for k in keys):d['second_read'] for d in pages['cells']}
        metrics=Counter()
        docs=set()
        catalogs=set()
        rows,cells=[],[]
        for ref in audit['packages']:
            obs=reader.json(ref)
            metrics.update(obs['metrics'])
            for directory in obs['inventory']:
                reader.file(directory)
                catalogs.add(directory['path'])
            for document in obs['documents']:
                item=document['item']
                if item.get('sha256'):
                    reader.file(dict(path=item['file'],sha256=item['sha256']))
                    docs.add(item['sha256'])
            row,items=adjudicate(obs,second,hist,spec)
            selection=sample.loc[row['package_id']]
            if row['weight']!=selection.weight or row['security_id']!=selection.security_id or row['arm']!=selection.arm:
                raise ValueError('抽样权重或身份不符')
            rows.append(row)
            cells.extend(d | dict(package_id=row['package_id']) for d in items)
        if len(rows)!=len(sample) or {r['package_id'] for r in rows}!=set(sample.index):
            raise ValueError('抽样分母或包键不一致')
        arms={k:weighted_rates([r for r in rows if r['arm']==k]) for k in ('forward','reverse')}
        repeated={key:len({r['security_id'] for r in rows if r[key]}) for key in ('amount_error','omitted','timing','version_conflict')}
        gate=quality_decision(arms,spec['quality_gate'],sum(x['early_equal'] for x in boundaries),repeated)
        grouped=[]
        for arm in arms:
            group=[r for r in rows if r['arm']==arm]
            for dimension,label in [('year',lambda r:r['period'][:4]),('quarter',lambda r:r['period'][-1]),('stratum',lambda r:r['stratum'])]:
                for v in sorted({label(r) for r in group}):
                    subset=[r for r in group if label(r)==v]
                    grouped.append(dict(arm=arm,dimension=dimension,value=v,packages=len(subset),
                        matched=sum(r['outcome']=='matched' for r in subset),confirmed=sum(r['outcome']=='confirmed_error' for r in subset),
                        undetermined=sum(r['outcome']=='undetermined' for r in subset),weighted_judgeable=weighted_rates(subset)['judgeable']['weighted']))
        outputs={}
        for name,data in [('packages',rows),('cells',cells),('strata',grouped)]:
            path=root/(name+'-'+fingerprint(data)[:16]+'.parquet')
            if not path.exists():
                parquet_new(pd.DataFrame(data),path)
            outputs[name]=file_reference(settings,path)
        json_new(dest,dict(kind='financial_exploration_quality_v1',dependencies=deps,outputs=outputs,
            arms=arms,outcomes={arm:dict(Counter(r['outcome'] for r in rows if r['arm']==arm)) for arm in arms},
            reasons=dict(Counter(i for r in rows for i in set(r['issues']))),metrics=dict(metrics),distinct_pdfs=len(docs),
            catalog_receipts=len(catalogs),
            field_inventory=counts,pressure_boundaries=boundaries,pressure_structural=stress,replay=replay,
            verified_display_unit_cases=reader.json(release['acceptance'])['coarser_confirmations'],
            repeated_issuers=repeated,decision=gate,model_run=False,impact_sample='awaits_paired_predictions_and_accounts'))
    return dest
