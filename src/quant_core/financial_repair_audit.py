"""Replay the original probability sample and a sealed holdout, without reading labels."""
from collections import Counter, defaultdict
from datetime import date,timedelta
from functools import lru_cache
from pathlib import Path
import re
import unicodedata

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT, within_root
from .financial_exploration import PLAN, FIELDS, inputs
from .financial_exploration_audit import compare_package
from .financial_exploration_assessment import adjudicate, weighted_rates, quality_decision
from .financial_exploration_pages import direct_cell
from .financial_filing_campaign import date_evidence
from .financial_filing_subjects import read
from .financial_repair_pages import compact, dated_cells, transition_tables, new_documents, instrument
from .financial_repair_issuance import KINDS,offering_evidence
from .financial_page_checks import SCALE
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference

POLICY=PROJECT_ROOT/'config/financial_exploration_repair_v2.json'
BASE=PROJECT_ROOT/'config/financial_exploration_release_v1.json'
KEYS=('package_id','pdf_sha256','page','period','field','column','day')


def rule_hashes():
    return {s:sha256(Path(__file__).with_name(s+'.py')) for s in
            ('financial_repair_audit','financial_repair_pages','financial_repair_issuance','financial_exploration_assessment',
             'financial_exploration_audit','financial_exploration_pages','financial_disclosure','financial_page_checks')}


def selected_window(p,catalogs,errors,docs):
    if errors or not catalogs:
        return 'B_directory_incomplete'
    entries=[e for c in catalogs for e in c['entries'] if p['arm']=='reverse' or e['announced_on']==p['day']]
    if any(instrument(e['title']) in KINDS for e in entries):
        return 'A_issuance_document_requires_matching'
    if docs:
        return 'applicable'
    if p['arm']=='forward':
        return 'B_supplier_day_without_comparable_original'
    for c in catalogs:
        start=date.fromisoformat(p['window_start'])
        for s in sorted(c.get('scans',[]),key=lambda s:s['start']):
            lo,hi=date.fromisoformat(s['start']),date.fromisoformat(s['end'])
            if lo<=start<=hi:
                start=hi+timedelta(days=1)
        if start<=date.fromisoformat(p['window_end']):
            return 'B_directory_completeness_unproven'
    return 'C_complete_directory_no_applicable_event'


@lru_cache(maxsize=16)
def pdf_text(path,digest):
    import fitz
    if sha256(path)!=digest:
        raise ValueError('PDF digest mismatch')
    with fitz.open(path) as pdf:
        return [p.get_text(sort=True) for p in pdf]


@lru_cache(maxsize=32)
def original_pages(path,digest,page):
    import pdfplumber
    if sha256(path)!=digest:
        raise ValueError('PDF digest mismatch')
    with pdfplumber.open(path,pages=range(max(1,page-4),page+1)) as doc:
        return [unicodedata.normalize('NFKC',p.extract_text(layout=True) or '') for p in doc.pages]


def independent(settings,item,d):
    path=within_root(settings.warehouse,item['file'])
    pages=original_pages(path,item['sha256'],d['page'])
    old=direct_cell(pages,d,item)
    if old=='matched_original':
        return old
    # second engine on the target row, with explicit YTD dates both before and after a page break
    cells=[f for f in dated_cells(pages,item) if f['field']==d['field'] and f['column']==d['column']
           and f['report_period']==d['period'] and f['original_unit']==d['unit'] and f['pdf_page']==len(pages)]
    if len(cells)==1 and abs(cells[0]['amount_cny']-d['original_cny'])<=.011:
        return 'matched_original'
    return old


def inspect_cell(settings,obs,docs,history,second):
    item=next(d['item'] for d in docs if d['item'].get('sha256')==obs['pdf_sha256'])
    q,day,field=obs['period'],obs['day'],obs['field']
    rows=[r for r in history if r['report_period']==q and r['supplier_day']<=day]
    earlier=[r for r in rows if r['supplier_day']<day]
    expected=obs['original_cny']
    prior_set={r[field] for r in earlier if r['supplier_day']==max(x['supplier_day'] for x in earlier)} if earlier else set()
    dates=sorted({r['supplier_day'] for r in earlier if r[field] is not None and abs(r[field]-expected)<=.011})
    values=obs['supplier_values']
    proof=None; other_report=None; alternative=[]; opening_trace=None
    if field=='total_assets' and len(values)==1 and values[0] is not None and abs(values[0]-expected)>.011:
        for doc in docs:
            it=doc['item']
            if it['announced_on']!=day or doc['status']!='read' or not it.get('file'):
                continue
            path=within_root(settings.warehouse,it['file'])
            pages=pdf_text(path,it['sha256'])
            # only use a unit inherited from the same document's signed statement when the schedule omits it
            units={f['original_unit'] for f in doc['facts'] if f['field']=='total_assets' and f['scope']=='consolidated'}
            for pair in transition_tables(pages, next(iter(units)) if len(units)==1 else None):
                if q==str(pair['year'])+'q4':
                    alternative.append(pair | dict(pdf_sha256=it['sha256']))
                if q==str(pair['year'])+'q4' and abs(float(pair['close'])-expected)<=.011 and abs(float(pair['opening'])-values[0])<=.011:
                    proof=pair | dict(pdf_sha256=it['sha256'],title=it['title'],url=it['url'])
            if it['sha256']!=item['sha256'] and it.get('quarter','')==str(int(q[:4])+1)+'q1':
                from .financial_disclosure import HEADING,VALUES,AMOUNT
                from .financial_repair_pages import signed
                scope=None; header=''; head_page=None
                for n,txt in enumerate(pages,1):
                    for line in txt.splitlines():
                        heading=HEADING.fullmatch(compact(line))
                        if heading:
                            scope=heading.groups();header='';head_page=n;continue
                        if scope!=('合并','资产负债表') or n-head_page>4:
                            continue
                        if len(header)<500:
                            header+=compact(line)
                        m=VALUES.search(line)
                        if m and compact(line[:m.start()])=='资产总计' and re.search('期末余额.*期初余额',header):
                            ns=re.findall(AMOUNT,m[1])
                            u=re.search('单位[:：](?:人民币)?(百万元|万元|千元|元)',header)
                            if u and len(ns)==2 and abs(float(signed(ns[1])*SCALE[u[1]])-values[0])<=.011:
                                opening_trace=dict(title=it['title'],pdf_sha256=it['sha256'],header_page=head_page,
                                    page=n,column='期初余额',unit=u[1],header=header[:220],policy_cause='unconfirmed')
            for f in doc['facts']:
                if (it['sha256']!=item['sha256'] and f['report_period']==q and f['field']==field and
                    f['scope']=='consolidated' and f.get('currency_confirmation')=='explicit' and abs(f['amount_cny']-values[0])<=.011):
                    other_report=dict(title=it['title'],sha256=it['sha256'],page=f['pdf_page'],column=f['column'])
    root='unresolved_period_or_scope'
    if proof:
        root='supplier_adjusted_opening_under_year_end'
    elif second=='matched_original':
        if opening_trace:
            root='supplier_matches_cofiled_opening_policy_unconfirmed'
        elif other_report:
            root='same_day_official_statements_disagree'
        elif obs['status']=='amount_difference':
            root='confirmed_amount_difference_cause_unknown'
        elif not values and prior_set=={expected}:
            root='same_value_no_repeat'
        elif not values and dates:
            root='prior_close_reprinted_latest_supplier_differs'
        elif not values and obs.get('error_dimension')=='omitted':
            root='first_or_changed_event_absent'
        else:
            root=obs['status']
    yr=int(q[:4]); qt=int(q[-1])
    target_end=f'{yr}-{qt*3:02}-{(31,30,30,31)[qt-1]}'
    value=values[0] if len(values)==1 else None
    return obs | dict(title=item['title'],filing_type=item['kind'],filing_period=item['quarter'],
        target_end=target_end,prior_equal_dates=dates,last_prior_values=sorted(prior_set,key=str),
        root=root,second_read=second,transition=proof,other_report=other_report,opening_trace=opening_trace,alternative_tables=alternative,
        difference=None if value is None else value-expected,relative_difference=None if value is None or not expected else (value-expected)/abs(expected),
        source_versions=[dict(version=r['version_id'],day=r['supplier_day'],if_adjusted=r['if_adjusted'],value=r[field]) for r in rows],
        evidence_scope=obs['scope'],accounting_basis='new_standard_opening_vs_prior_close' if proof else 'not_independently_established')


def assess_revision(settings, audit_path, purpose, *, frame_path, baseline_release=BASE):
    spec,strict,reader,_,parts,_,_=inputs(settings)
    base=read(baseline_release)
    if sha256(PLAN)!=base['protocol_sha256'] or base['quality']['sha256']!=read(POLICY)['baseline_quality']:
        raise ValueError('wrong development baseline')
    audit=read(audit_path);frame=read(frame_path)
    if audit['dependencies']['frame']!=file_reference(settings,frame_path) or purpose not in ('development','holdout'):
        raise ValueError('sample receipt mismatch')
    rules=rule_hashes()
    if purpose=='holdout' and (frame.get('rules')!=rules or frame['dependencies']['repair_protocol']!=sha256(POLICY)):
        raise ValueError('holdout protocol was changed after freeze')
    ref=file_reference(settings,audit_path)
    deps=dict(purpose=purpose,protocol=sha256(POLICY),frame=file_reference(settings,frame_path),audit=ref,
              baseline_quality=base['quality'],rules=rules)
    root=settings.reports/'financial_repair_quality_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            for r in read(dest)['packages']:
                reader.file(r)
            return dest
        baseline=reader.json(base['quality'])
        with duckdb.connect() as con:
            sample=con.read_parquet(str(reader.file(frame['outputs']['sample']))).df().set_index('package_id')
            old=con.read_parquet(str(reader.file(baseline['outputs']['packages']))).df().set_index('package_id')
            raw=con.execute("SELECT security_id,report_period,announced_on::DATE::VARCHAR AS supplier_day,version_id,if_adjusted,"+
                ','.join(FIELDS)+' FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?)) ORDER BY 1,2,3,4',
                [parts,sorted(set(sample.security_id))]).df()
        histories={k:g.astype(object).where(g.notna(),None).to_dict('records') for k,g in raw.groupby('security_id')}
        refs=[]; packs=[]; cases=[]; changes=[]; meters=Counter(); supplementary=Counter()
        offering_cache=settings.reports/'financial_repair_offering_cache_v2'
        offering_cache.mkdir(exist_ok=True)
        for ix,r in enumerate(audit['packages']):
            original=reader.json(r);p=original['package']; pid=p['package_id']; local=root/(pid+'.json')
            chosen=sample.loc[pid]
            if p['security_id']!=chosen.security_id or p['weight']!=chosen.weight or p['probability']!=chosen.probability or p['arm']!=chosen.arm:
                raise ValueError('sampling identity or weight changed')
            if not local.exists():
                cats=[reader.json(c) for c in original['inventory']]
                entries=[e for c in cats for e in c['entries']]
                docs,moves=new_documents(settings,original['documents'],entries)
                notices=[]
                for d in list(docs):
                    it=d['item']
                    if it['kind'] not in ('unassigned_correction','correction_notice') or not it.get('file'):
                        continue
                    if not date_evidence(it):
                        continue
                    txt=pdf_text(within_root(settings.warehouse,it['file']),it['sha256'])
                    evidence=next(((i+1,m[0]) for i,t in enumerate(txt) for m in [re.search(
                        r'不涉及(?:对)?(?:公司)?财务报表(?:的)?(?:调整|更正)|财务报表(?:数据)?(?:未发生变化|未作调整)',compact(t))] if m),None)
                    if evidence:
                        notices.append(dict(sha256=it['sha256'],page=evidence[0],claim=evidence[1],title=it['title']))
                        docs.remove(d)
                hist=histories.get(p['security_id'],[])
                review=compare_package(p,docs,hist,directory_complete=not original['directory_failures'])
                window=selected_window(p,cats,original['directory_failures'],docs)
                offerings,cost=offering_evidence(settings,p,entries,offering_cache) if (
                    p['arm']=='forward' and window.startswith('A_') and not docs) else ([],{})
                seconds={}; items={d['item'].get('sha256'):d['item'] for d in docs}
                for d in review['details']:
                    if d['status'] in ('amount_difference','supplier_missing_field','supplier_conflict') or d['status'].startswith('omitted_'):
                        seconds[(pid,*(d[k] for k in KEYS[1:]))]=independent(settings,items[d['pdf_sha256']],d)
                hh=defaultdict(list)
                for row in hist:
                    hh[p['security_id'],row['report_period']].append(row | {'day':row['supplier_day']})
                row,obs=adjudicate(original | dict(documents=docs,review=review),seconds,hh,spec)
                special=[]
                for d in obs:
                    if not spec['first_period']<=d['period']<=spec['last_period']:
                        continue
                    key=(pid,*(d[k] for k in KEYS[1:]))
                    if key in seconds:
                        special.append(inspect_cell(settings,d,docs,hist,seconds[key]) |
                                       dict(security_id=p['security_id'],stock_code=p['stock_code'],package_id=pid))
                # A reprinted initial amount is not proof the updated filing changed it. A wrong latest value remains material.
                roots={s['root'] for s in special}
                if 'prior_close_reprinted_latest_supplier_differs' in roots:
                    row['omitted']=any(s['error_dimension']=='omitted' and s['root']!='prior_close_reprinted_latest_supplier_differs' for s in special)
                    row['material']=True
                unresolved_issuance=window.startswith('A_')
                if unresolved_issuance:
                    row['issues']=sorted(set(row['issues'])|{'issuance_scope_unverified'})
                    row['unknown']=True
                    if not row['material']:
                        row.update(judgeable=False,outcome='undetermined')
                if not row['material'] and row['unknown']:
                    row.update(judgeable=False,outcome='undetermined')
                prev=None if purpose!='development' else old.loc[pid]
                json_new(local,dict(package=row,prior=None if prev is None else dict(outcome=prev.outcome,issues=list(prev.issues),judgeable=bool(prev.judgeable)),
                    window=window,changes=moves,notice_scope=notices,special=special,details=obs,
                    targeted_issuance=offerings,offering_resources=cost,
                    directory=original['inventory'],old_package=r))
            v=read(local)
            refs.append(file_reference(settings,local)); packs.append(v['package'] | dict(window=v['window']))
            cases.extend(v['special']);meters.update(original['metrics']);supplementary.update(v['offering_resources'])
            if v['prior']:
                changes.append((v['prior']['outcome'],v['package']['outcome']))
            if (ix+1)%40==0:
                print(purpose,ix+1,flush=True)
        if len(packs)!=len(sample) or {p['package_id'] for p in packs}!=set(sample.index):
            raise ValueError('sample denominator differs')
        arms={a:weighted_rates([p for p in packs if p['arm']==a]) for a in ('forward','reverse')}
        applicable={a:weighted_rates([p for p in packs if p['arm']==a and not p['window'].startswith('C_')]) for a in arms}
        unique={(c['security_id'],c['period'],c['field'],c['day'],c['pdf_sha256'],c['column']):c for c in cases}
        roots={k:len({c['security_id'] for c in unique.values() if c['root']==k}) for k in sorted({c['root'] for c in cases})}
        systematic={k:n for k,n in roots.items() if k=='supplier_adjusted_opening_under_year_end'}
        early=sum(b['early_equal'] for b in baseline['pressure_boundaries'])
        result=quality_decision(arms,spec['quality_gate'],early,systematic)
        json_new(dest,dict(kind='financial_repair_quality_v2',dependencies=deps,packages=refs,arms=arms,
            applicable_only=applicable,windows=dict(Counter(p['window'] for p in packs)),
            issues=dict(Counter(s for p in packs for s in set(p['issues']))),
            transitions={' -> '.join(k):n for k,n in Counter(changes).items()},root_issuers=roots,
            repeated_categories={k:len({p['security_id'] for p in packs if p[k]}) for k in ('amount_error','omitted','timing')},
            systematic=systematic,early=early,unique_exception_cells=len(unique),resource_meters=dict(meters),offering_resources=dict(supplementary),
            decision=result,completed_at=utc_now(),return_data_read=False))
    return dest

