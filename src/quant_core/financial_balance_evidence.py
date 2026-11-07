"""Re-open the immutable case documents; preserve observations, dates and all unresolved controls."""
from collections import defaultdict
from decimal import Decimal

from .config import PROJECT_ROOT
from .financial_balance_facts import fact, located, restated_column
from .financial_balance_probe import POLICY
from .financial_disclosure import compact
from .financial_filing_subjects import read
from .financial_page_checks import SCALE

LOCATORS=PROJECT_ROOT/'config/financial_balance_locators_v1.json'
CAMPAIGN=PROJECT_ROOT/'config/financial_release_v2.json'


def receipt(reader,item):
    path=reader.file(dict(path=item['file'],sha256=item['sha256']))
    meta=path.with_suffix('.json')
    if meta.exists():
        record=read(meta)
        if record.get('sha256')==item['sha256']:
            return record.get('received_at') or record.get('retrieved_at')
    return item.get('retrieved_at')


def build_cases(reader,release,acceptance,originals):
    import fitz
    cases=[]
    for name,cohort in [('original_cases','development'),('holdout_exceptions','seen_holdout')]:
        for c in reader.json(acceptance['outputs'][name]):
            if cohort=='development' or c['root']=='supplier_adjusted_opening_under_year_end':
                cases.append(c|dict(cohort=cohort))
    if len(cases)!=24 or len({(c['security_id'],c['period'],c['field'],c['day']) for c in cases})!=24:
        raise ValueError('changed regression case universe')
    wanted={c['package_id'] for c in cases}
    items={}
    for name in ('development','holdout'):
        for ref in reader.json(release[name])['packages']:
            pkg=reader.json(ref)
            if pkg['package']['package_id'] in wanted:
                for d in reader.json(pkg['old_package'])['documents']:
                    if it:=d['item'].get('sha256'):
                        items[it]=d['item']
    facts=[]
    for c in cases:
        it=items[c['pdf_sha256']]
        recv=receipt(reader,it)
        c['original_received_at']=recv
        if c['field']!='total_assets':
            c['source_class']='unchanged_flow_no_repeat'; continue
        header=c.get('main_header') or {}
        tr=c.get('transition')
        role='original_close' if c['column']=='current' and it['kind']=='report' else 'dated_close_as_presented'
        if c['second_read']!='matched_original' or c['scope']!='consolidated' or c['basis']!='instant':
            c['source_class']='undetermined'; continue
        if tr:
            t=items[tr['pdf_sha256']]
            tr_recv=receipt(reader,t)
            if t['announced_on']!=c['day'] or tr['close_date']!=c['target_end']:
                raise ValueError('dated transition table is not the claimed event')
            if Decimal(tr['close'])!=Decimal(str(c['original_cny'])):
                raise ValueError('transition and identified close disagree')
            amt=Decimal(tr['opening'])/SCALE[tr['unit']]
            facts.append(fact(c['security_id'],c['period'],t['announced_on'],'adjusted_next_opening',
                              tr['opening_date'],amt,tr['unit'],tr['scope'],'CNY','new_policy_opening',t,
                              tr['amount_page'],tr['header_page'],tr['header'],'opening',tr_recv))
            c['source_class']='adjusted_next_opening_under_period_end'
        else:
            c['source_class']={'confirmed_amount_difference_cause_unknown':'difference_cause_unknown',
                'original_and_updated_close_match_latest_supplier_differs':'reprint_prior_close_gap',
                'supplier_matches_cofiled_opening_policy_unconfirmed':'cofiled_opening_cause_unconfirmed'}.get(c['root'],'undetermined')
        lines=' '.join(header.get('lines',[]))
        # Explicit restatement caption in the main statement, never inferred from the numeric change.
        caption=None
        if '经重述' in lines and c['column']=='comparative' and tr and header.get('page'):
            with fitz.open(reader.file(dict(path=it['file'],sha256=it['sha256']))) as pdf:
                caption=restated_column(pdf[header['page']-1],c['target_end'])
            if caption:
                role='restated_close'
        hp=header.get('page') or (tr['header_page'] if tr and tr['pdf_sha256']==it['sha256'] else None)
        use_transition=not header and tr and tr['pdf_sha256']==it['sha256']
        f=fact(c['security_id'],c['period'],c['day'],role,c['target_end'],c['original_amount'],c['unit'],
               c['scope'],'CNY','explicitly_restated' if role=='restated_close' else 'as_presented_in_named_statement',
               it,tr['amount_page'] if use_transition else c['page'],hp,lines or (tr['header'] if use_transition else ''),
               'transition_prior_close' if use_transition else c['column'],recv)
        facts.append(f|dict(restatement_column_evidence=caption))
        for o in (c.get('prior_document_comparison') or {}).get('originals',[]):
            if not o.get('same_dated_close'): continue
            path=reader.file(o['pdf'])
            for cand in o['candidates']:
                if cand['currency_confirmation']!='explicit' or cand['scope']!='consolidated': continue
                item=dict(sha256=o['pdf']['sha256'],title=o['title'],url=cand['source_url'],quarter=c['filing_period'])
                n=cand['pdf_page']
                with fitz.open(path) as doc:
                    header=' '.join(compact(l) for pg in range(max(0,n-4),n) for l in doc[pg].get_text(sort=True).splitlines()
                                  if '期末余额' in l or ('年' in l and '月' in l and '日' in l))[:350]
                value=Decimal(str(cand['amount_cny']))/SCALE[cand['original_unit']]
                facts.append(fact(c['security_id'],c['period'],o['day'],
                    'original_close' if cand['column']=='current' else 'dated_close_as_presented',c['target_end'],
                    value,cand['original_unit'],'consolidated','CNY','as_presented_in_named_statement',item,n,None,
                    header,cand['column'],receipt(reader,dict(file=o['pdf']['path'],sha256=o['pdf']['sha256']))))
    named_docs=defaultdict(list)
    for c in originals['cases']:
        named_docs[c['stock_code'],c['period']].extend(c['documents'])
    policy=read(POLICY)
    controls={s:(q,t) for s,q,t in policy['controls']}
    for issuer in reader.json(read(CAMPAIGN)['campaign'])['issuers']:
        if issuer['symbol'] in controls:
            for it in reader.json(issuer['inventory'])['documents']:
                if it['kind']=='report':
                    named_docs[issuer['symbol'],it['quarter']].append(it)
    checks=[]
    for loc in read(LOCATORS)['rows']:
        code,_,q,*_=loc
        target=controls.get(code,(q,None))[0]
        docs=named_docs[code,q]
        if not docs: checks.append(dict(stock_code=code,period=target,filing=q,status='missing_document'))
        for it in docs:
            base=dict(stock_code=code,period=target,filing=q,group='fixed_control' if code in controls else 'first_original',
                      title=it['title'],day=it['announced_on'])
            if not it.get('file') or '正文' in it['title'] or '摘要' in it['title']:
                checks.append(base|dict(status='ancillary_or_unavailable')); continue
            recv=receipt(reader,it)
            with fitz.open(reader.file(dict(path=it['file'],sha256=it['sha256']))) as pdf:
                result=located(pdf,it,loc,target,recv)
            checks.append(base|result)
            if 'fact' in result: facts.append(result['fact'])
    return cases,facts,checks
