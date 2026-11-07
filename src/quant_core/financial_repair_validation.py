"""Hash-bound quality and full-denominator acceptance; no labels, scores or account inputs."""
from collections import Counter,defaultdict
from pathlib import Path

import duckdb
import pandas as pd
import math

from .bulk_month import fingerprint
from .financial_exploration import PLAN,inputs
from .financial_exploration_assessment import weighted_rates,quality_decision,boundary_pressure
from .financial_filing_subjects import read
from .financial_repair_audit import BASE,POLICY,rule_hashes
from .financial_repair_originals import trace_missing
from .financial_repair_pages import compact
from .financial_disclosure import HEADING,VALUES,AMOUNT
from .lake import json_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .config import PROJECT_ROOT


def recompute(reader,manifest,gate):
    rows=[]; proofs=defaultdict(set)
    for ref in manifest['packages']:
        obj=reader.json(ref);p=obj['package'];rows.append(p)
        for c in obj['special']:
            if c['root']=='supplier_adjusted_opening_under_year_end' and c['transition']:
                proofs[c['root']].add(c['security_id'])
    if len({p['package_id'] for p in rows})!=len(rows) or len(rows)!=280:
        raise ValueError('invalid package denominator')
    arms={a:weighted_rates([p for p in rows if p['arm']==a]) for a in ('forward','reverse')}
    result=quality_decision(arms,gate,manifest['early'],{k:len(v) for k,v in proofs.items()})
    if arms!=manifest['arms'] or result!=manifest['decision'] or manifest['dependencies']['rules']!=rule_hashes():
        raise ValueError('leaf evidence does not support quality decision')
    return result


def evidence_counts(reader,quality):
    from .financial_repair_issuance import KINDS
    causes=Counter();cost=Counter();pdfs=set();dirs=set();classes=Counter()
    groups=defaultdict(list);issuance=Counter()
    for receipt in quality['packages']:
        unit=reader.json(receipt);p=unit['package'];obs=reader.json(unit['old_package']);issues=set(p['issues'])
        docs=[d['item'] for d in obs['documents'] if d['item'].get('sha256')]
        pdfs.update(d['sha256'] for d in docs);dirs.update(c['path'] for c in obs['inventory'])
        flags=set()
        if docs and issues&{'core_fields_not_all_parsed','issuer_unconfirmed','no_comparable_original'} or unit['window'].startswith('A_'):
            flags.add('A_original_not_fully_matched')
        if obs['directory_failures'] or unit['window'].startswith('B_') or issues&{'invalid_pdf_response','unverified_directory_date_or_url'}:
            flags.add('B_missing_directory_or_comparable_original')
        if unit['window'].startswith('C_'):
            flags.add('C_no_applicable_official_event')
        if p['omitted']:
            flags.add('D_confirmed_missing_first_or_changed_event')
        if issues&{'incomparable_original','correction_scope_unresolved','issuer_code_conflict','second_engine_period_unresolved',
                'display_precision_unresolved','omitted_comparison_unknown_history'}:
            flags.add('E_unresolved_financial_scope_period_or_version')
        classes.update(flags)
        causes.update(set(i['reason'] for i in unit['changes']))
        for v in unit['targeted_issuance']:
            issuance[v['instrument']+':'+v['status']]+=1
        for dimension,value in [('year',p['period'][:4]),('quarter',p['period'][-1]),('stratum',p['stratum'])]:
            groups[p['arm'],dimension,value].append(p)
    strata=[]
    for (arm,dimension,value),rows in sorted(groups.items()):
        rates=weighted_rates(rows)
        strata.append(dict(arm=arm,dimension=dimension,value=value,packages=len(rows),
            judgeable=rates['judgeable'],material=rates['material'],omitted=rates['omitted'],unknown=rates['unknown']))
    return dict(classes=dict(classes),change_packages=dict(causes),targeted_issuance=dict(issuance),official_documents=len(pdfs),
        catalog_receipts=len(dirs),strata=strata)


def matched_cells(con,reader,man,desired=None):
    cells=[]; metrics=Counter()
    for ref in man['packages']:
        obj=reader.json(ref);p=obj['package']
        specials={(r['period'],r['field'],r['day'],r['pdf_sha256'],r['column']):r for r in obj['special']}
        for d in obj['details']:
            k=(d['period'],d['field'],d['day'],d['pdf_sha256'],d['column'])
            if desired is not None and (p['package_id'],*k) not in desired:
                continue
            if desired is None and k not in specials:
                continue
            s=specials.get(k,{})
            row=con.execute("""SELECT native_value,field_guard,strict_status,strict_value,bad_date,same_day_conflict,
                supported,balance_ok,v1_guard,repair_guard FROM facts WHERE security_id=? AND report_period=? AND field=?
                AND day<=?::DATE ORDER BY day DESC LIMIT 1""",[p['security_id'],*k[:3]]).fetchone()
            admitted=bool(row and not row[1] and not row[4] and not row[5] and row[6]
                          and (d['field']!='total_assets' or row[7]) and row[0] is not None
                          and (row[2]!='valid' or abs(row[3]-row[0])<=.011))
            state='blocked_or_unavailable' if not admitted else 'agrees' if abs(row[0]-d['original_cny'])<=.011 else 'differs'
            metrics[state]+=1
            cells.append(d|s|dict(package_id=p['package_id'],security_id=p['security_id'],stock_code=p['stock_code'],
                v2_supplier_at_next_midnight=state,last_guard=row[1] if row else None,
                v1_observation=desired.get((p['package_id'],*k)) if desired is not None else None))
    return cells,dict(metrics)


def temporal_acceptance(con,reader,core):
    from .financial_repair_dataset import revised_query
    prefixes=[]
    # Fixed earliest dated exception per issuer; both datasets truncated at the same cut.
    cuts=con.execute("""SELECT security_id,min(day) AS cut FROM new_facts WHERE new_root IS NOT NULL
        GROUP BY security_id ORDER BY sha256(security_id) LIMIT 5""").fetchall()
    source=reader.json(core['dependencies']['source'])
    for sid,cut in cuts:
        with duckdb.connect() as short:
            short.execute('CREATE TEMP TABLE original AS SELECT * FROM read_parquet(?) WHERE security_id=? AND day<=?',
                [str(reader.file(source['outputs']['field_events'])),sid,cut])
            short.execute('''CREATE TEMP TABLE findings AS SELECT security_id,report_period,field,day,new_root AS root,
                established_close AS amount FROM read_parquet(?) WHERE security_id=? AND day<=? AND new_root IS NOT NULL''',
                [str(reader.file(core['outputs']['field_events'])),sid,cut])
            keys='report_period,field,day,native_value,repair_guard,'
            got=short.execute('SELECT '+keys+'effective_guard FROM ('+revised_query()+') ORDER BY 1,2,3').fetchall()
            expected=con.execute('SELECT '+keys+'field_guard FROM new_facts WHERE security_id=? AND day<=? ORDER BY 1,2,3',
                [sid,cut]).fetchall()
            if not got or got!=expected:
                raise ValueError('future financial records changed a historical field')
            prefixes.append(dict(security_id=sid,cut=str(cut),field_events=len(got)))
    events=con.execute("""SELECT * FROM read_parquet(?) WHERE supplier_profit IS NOT NULL AND supplier_cash IS NOT NULL
        QUALIFY row_number() OVER(PARTITION BY right(report_period,1) ORDER BY sha256(security_id||report_period||day::VARCHAR))<=3""",
        [str(reader.file(core['outputs']['factor_events']))]).df().to_dict('records')
    n=0
    for e in events:
        q=pd.Period(e['report_period'],freq='Q')
        for tag,field in [('profit','net_profit'),('cash','operating_cashflow')]:
            vals={}
            for key in e['supplier_'+tag+'_sources'].split('|'):
                tier,per,var,day=key.replace(':','/',1).split('/')
                if tier!='supplier_exploratory' or pd.Timestamp(day)>e['day']:
                    raise ValueError('non-supplier or future factor component')
                val=con.execute('SELECT native_value FROM new_facts WHERE security_id=? AND report_period=? AND field=? AND day=?',
                    [e['security_id'],per,var,day]).fetchone()
                vals[pd.Period(per,freq='Q'),var]=val[0]
            ttm=vals[q,field] if q.quarter==4 else vals[pd.Period(f'{q.year-1}q4',freq='Q'),field]+vals[q,field]-vals[q-4,field]
            ratio=ttm/((vals[q,'total_assets']+vals[q-4,'total_assets'])/2)
            if not math.isclose(ratio,e['supplier_'+tag],rel_tol=1e-12,abs_tol=1e-12):
                raise ValueError('independent TTM/average asset mismatch')
            n+=1
    if len(cuts)!=5 or n!=24:
        raise ValueError('incomplete real dated replay')
    return dict(truncated_prefixes=prefixes,independent_ratios=n)


def acceptance(settings,dev_path,hold_path,frame_path,core_path,mart_path,impact_path):
    spec,strict,reader,_,_,_,_=inputs(settings)
    base=read(BASE);v1=reader.json(base['quality'])
    names=dict(development=dev_path,holdout=hold_path,holdout_frame=frame_path,core=core_path,dataset=mart_path,impact=impact_path)
    originals=trace_missing(settings)
    deps={k:file_reference(settings,p) for k,p in names.items()}|dict(protocol=sha256(POLICY),implementation=sha256(__file__),
        original_vs_update=file_reference(settings,originals))
    dev,hold,frame,core,mart,impact=(read(p) for p in names.values())
    if (frame['dependencies']['development']!=deps['development'] or hold['dependencies']['frame']!=deps['holdout_frame']
            or core['dependencies']['samples']!=[deps['development']] or mart['dependencies']['core']!=deps['core']
            or impact['dependencies']['after']!=deps['dataset'] or hold['dependencies']['purpose']!='holdout'):
        raise ValueError('release dependency mismatch')
    root=settings.reports/'financial_repair_acceptance_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True);dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            for ref in read(dest)['outputs'].values():
                reader.file(ref)
            return dest
        decisions={a:recompute(reader,m,spec['quality_gate']) for a,m in [('development',dev),('holdout',hold)]}
        reasons=[a+':'+s for a,v in decisions.items() for s in v['reasons']]
        with duckdb.connect(config={'threads':2,'memory_limit':'2GB'}) as con:
            old_frame=reader.json(base['frame'])
            for table,ref in [('development_frame',old_frame['outputs']['sample']),('held_frame',frame['outputs']['sample'])]:
                con.read_parquet(str(reader.file(ref))).create_view(table)
            invalid=con.execute("""SELECT (SELECT count(*)<>280 OR count(DISTINCT package_id)<>280
                OR max(abs(weight*probability-1))>1e-10 OR max(abs(probability-draw_n::DOUBLE/frame_n))>1e-10 FROM held_frame)
                OR EXISTS(SELECT security_id FROM held_frame INTERSECT SELECT security_id FROM development_frame)
                OR EXISTS(SELECT period,arm FROM held_frame GROUP BY ALL HAVING count(*)<>4)
                OR EXISTS(SELECT period FROM held_frame WHERE arm='reverse' GROUP BY period HAVING abs(sum(weight)-?)>.001)""",
                [frame['remaining_issuers']]).fetchone()[0]
            if invalid:
                raise ValueError('overlap, frame probability or quarter weight does not reconcile')
            ref=reader.json(base['frame'])['outputs']['issuer_metadata']
            con.read_parquet(str(reader.file(ref))).create_view('meta')
            con.read_parquet(str(reader.file(core['outputs']['field_events']))).create_view('facts')
            boundary=boundary_pressure(con,reader,strict)
            if any(r['early_equal'] for r in boundary):
                reasons.append('critical_early_value')
            if len(boundary)!=len(v1['pressure_boundaries']):
                raise ValueError('original boundary pressure denominator changed')
            keys=['package_id','period','field','day','pdf_sha256','column']
            orig=con.read_parquet(str(reader.file(v1['outputs']['cells']))).df().to_dict('records')
            desired={tuple(c[k] for k in keys):c['adjudicated'] for c in orig if c['error_dimension'] in ('amount_error','omitted') or c['adjudicated'].startswith('second_engine_')}
            known,dev_effect=matched_cells(con,reader,dev,desired)
            annex={(c['security_id'],c['period'],c['updated_on']):c for c in read(originals)['cases']}
            by_hash={}
            for ref in reader.json(base['audit'])['packages']:
                for d in reader.json(ref)['documents']:
                    if d['item'].get('sha256'):
                        by_hash[d['item']['sha256']]=d['item']
            from .financial_repair_audit import pdf_text
            from .financial_page_checks import HEADINGS
            from .financial_repair_pages import signed,DATED
            import re
            for c in known:
                it=by_hash[c['pdf_sha256']]
                pages=pdf_text(reader.file(dict(path=it['file'],sha256=it['sha256'])),it['sha256'])
                target=HEADINGS[c['field']]
                header=[];loc=None
                for n in range(max(0,c['page']-6),c['page']):
                    for line in pages[n].splitlines():
                        h=HEADING.fullmatch(compact(line))
                        if h:
                            loc=n+1 if h.groups()==('合并',target) else None
                            header=[]
                        elif loc and len(header)<15 and line.strip():
                            header.append(compact(line))
                        if n+1==c['page'] and loc and re.match(r'(资产总计|[一二三四五六七]、净利润|经营活动产生的现金流量净额)',compact(line)):
                            break
                c['main_header']=dict(page=loc,lines=header[:15],filing_period=it['quarter'],title=it['title'],
                    document_sha256=it['sha256'],source_url=it['url'],retrieval='original immutable PDF receipt')
                if c.get('root')=='confirmed_amount_difference_cause_unknown' and c['field']=='total_assets':
                    # A zero-change official transition table is negative evidence against the opening-balance explanation.
                    rows=[];header='';start=None;got_header=None
                    for n,txt in enumerate(pages,1):
                        for ln in txt.splitlines():
                            h=HEADING.fullmatch(compact(ln))
                            if h:
                                start=n if h.groups()==('合并','资产负债表') else None
                                header='';got_header=None;continue
                            if start is None or n>start+4:
                                continue
                            if got_header is None and len(header)<500:
                                header+=compact(ln)
                                dates=[tuple(map(int,x)) for x in DATED.findall(header)]
                                y=int(c['period'][:4])
                                if dates[-2:]==[(y,12,31),(y+1,1,1)] and '调整数' in header:
                                    got_header=header
                            m=VALUES.search(ln)
                            if got_header and m and compact(ln[:m.start()])=='资产总计':
                                ns=re.findall(AMOUNT,m[1])
                                if len(ns)==2 and signed(ns[0])==signed(ns[1]):
                                    rows.append(dict(header_page=start,amount_page=n,header=got_header,
                                        printed_close=ns[0],printed_opening=ns[1],pdf_sha256=it['sha256']))
                    c['zero_change_transition_tables']=rows
                prior=annex.get((c['security_id'],c['period'],c['day']))
                if prior:
                    c['prior_document_comparison']=prior
                    if prior['classification']=='original_and_updated_close_match':
                        c['root']='original_and_updated_close_match_latest_supplier_differs'
            missing=set(desired)-{tuple(c[k] for k in keys) for c in known}
            for k in sorted(missing):
                known.append(dict(zip(keys,k))|dict(v1_observation=desired[k],root='original_exception_not_reproduced',v2_supplier_at_next_midnight='undetermined'))
            independent,held_effect=matched_cells(con,reader,hold)
            for prefix,path in [('base',reader.file(reader.json(base['core'])['outputs']['field_events'])),('new',reader.file(core['outputs']['field_events']))]:
                con.read_parquet(str(path)).create_view(prefix+'_facts')
            if con.execute("""SELECT EXISTS(SELECT security_id,report_period,day,field,native_value,supplier_versions FROM base_facts
                 EXCEPT SELECT security_id,report_period,day,field,native_value,supplier_versions FROM new_facts)
                 OR (SELECT count(*) FROM base_facts)<>(SELECT count(*) FROM new_facts)""").fetchone()[0]:
                raise ValueError('supplier raw versions or event keys changed')
            temporal=temporal_acceptance(con,reader,core)
        def write(name,obj):
            path=root/(name+'-'+fingerprint(obj)[:16]+'.json')
            if not path.exists():
                json_new(path,obj)
            return file_reference(settings,path)
        outputs=dict(original_cases=write('original-cases',known),holdout_exceptions=write('holdout-exceptions',independent))
        outputs['sample_breakdown']=write('sample-breakdown',{k:evidence_counts(reader,x) for k,x in
            [('development',dev),('holdout',hold)]})
        protections={}
        for filename in ('financial_release_v1.json','financial_release_v2.json','financial_release_v3.json'):
            rel=read(PROJECT_ROOT/'config'/filename);refs=[v for v in rel.values() if isinstance(v,dict) and {'path','sha256'}<=v.keys()]
            for name in ('core','mart'):
                doc=reader.json(rel[name])
                refs.extend(v for v in doc.values() if isinstance(v,dict) and {'path','sha256'}<=v.keys())
                refs.extend(v for v in doc.get('partitions',[]) if isinstance(v,dict) and {'path','sha256'}<=v.keys())
            for ref in refs:
                reader.file(ref)
            protections[filename]=len({r['path'] for r in refs})
        v1mart=reader.json(base['dataset'])
        for ref in [*v1mart['months'].values(),*v1mart['outputs'].values(),*reader.json(base['core'])['outputs'].values()]:
            reader.file(ref)
        json_new(dest,dict(kind='financial_repair_acceptance_v2',dependencies=deps,outputs=outputs,
            model_gate=dict(status='blocked' if reasons else 'eligible_for_frozen_exploration',reasons=reasons),
            decisions=decisions,known_cases=len(desired),unique_old_events=len({tuple(c[k] for k in ('security_id','period','field','day'))
                for c in known if c.get('security_id')}),known_case_roots=dict(Counter(c.get('root',c.get('adjudicated')) for c in known)),
            frozen_pressure=boundary,old_case_post_repair=dev_effect,holdout_exception_post_repair=held_effect,
            holdout_applied_to_dataset=False,source_field_versions_preserved=True,coverage=impact['summary'],
            temporal_checks=temporal,old_release_files=protections,old_exploration_months=len(v1mart['months']),
            holdout_weights_checked=True,issuer_overlap_with_development=0,return_data_read=False,created_at=utc_now()))
    return dest

