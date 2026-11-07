"""双向公告概率样本。每个抽中包留存全部目录、原页、供方行及未判定项目。"""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import hashlib
from pathlib import Path
import threading
import uuid

import duckdb
import pandas as pd
import requests

from .bulk_month import fingerprint
from .config import within_root
from .financial_disclosure import read_statements
from .financial_exchange_directory import exchange_directory
from .financial_exploration import FIELDS, PLAN, inputs, rank
from .financial_filing_campaign import classify_title, date_evidence, pdf_bytes
from .financial_filing_subjects import read, signature
from .financial_publication_index import official_copies
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference


def compare_package(package, documents, supplier, *, directory_complete=True):
    """只用有证据的期间/合并列作比较。缺文件、空窗口和真正缺版分别留痕。"""
    forward = package['arm'] != 'reverse'
    day = package.get('day')
    period = package['period']
    details, issues = [], []
    if not directory_complete:
        issues.append('directory_incomplete')
    for doc in documents:
        item = doc['item']
        when = item['announced_on']
        if forward and when != day:
            continue
        if doc['status'] != 'read':
            issues.append(doc['status'])
            continue
        if item['kind'] not in ('report','corrected_report'):
            issues.append('correction_scope_unresolved')
            continue
        for fact in doc['facts']:
            q,field=fact['report_period'],fact['field']
            if field not in FIELDS or (forward and q!=period):
                continue
            hits = [v for v in supplier if v['report_period']==q and v['supplier_day']==when]
            amounts = {v[field] for v in hits}
            prev = [v for v in supplier if v['report_period']==q and v['supplier_day']<when and v[field] is not None]
            prior_amounts = {v[field] for v in prev if v['supplier_day']==max(z['supplier_day'] for z in prev)} if prev else set()
            step = Decimal(1).scaleb(-2)
            comparable = (fact['scope']=='consolidated' and fact['currency']=='CNY'
                          and fact.get('currency_confirmation')=='explicit'
                          and fact['period_basis']==('instant' if field=='total_assets' else 'ytd')
                          and not fact.get('independent_conflict') and not fact.get('evidence_issue'))
            expected = float(fact['amount_cny'])
            if not comparable:
                status='incomparable_original'
            elif not hits:
                if fact['column']=='comparative' and prior_amounts=={expected}:
                    status='omitted_unchanged_confirmation'
                elif fact['column']=='comparative' and not prior_amounts:
                    status='omitted_comparison_unknown_history'
                else:
                    status='omitted_current_or_changed'
            elif len(amounts)!=1:
                status='supplier_conflict'
            elif amounts=={None}:
                status='supplier_missing_field'
            elif abs(Decimal(str(next(iter(amounts))))-Decimal(str(expected)))<=step:
                status='matched'
            else:
                # 不把较粗单位显示产生的尾差当作错误，未定位印刷末位时保留待核。
                scale={'元':1,'千元':1000,'万元':10000,'百万元':1000000}[fact['original_unit']]
                gap=abs(next(iter(amounts))-expected)
                status='display_precision_unresolved' if gap<=scale/2 else 'amount_difference'
            details.append(dict(period=q, field=field, day=when, column=fact['column'], status=status,
                original_cny=expected,unit=fact['original_unit'],scope=fact['scope'],basis=fact['period_basis'],
                original_amount=str(Decimal(str(expected)) / {'元':1,'千元':1000,'万元':10000,'百万元':1000000}[fact['original_unit']]),
                pdf_sha256=item['sha256'],page=fact['pdf_page'],url=item['url'],supplier_versions=[v['version_id'] for v in hits],
                supplier_values=[v[field] for v in hits]))
        wanted=period if forward else item['quarter']
        observed={c['field'] for c in details if c['pdf_sha256']==item['sha256'] and c['period']==wanted}
        if observed!=set(FIELDS):
            issues.append('core_fields_not_all_parsed')
    if not details:
        issues.append('no_comparable_original')
    if forward and not any(d['item']['announced_on']==day for d in documents):
        issues.append('supplier_date_without_linked_original')
    if not forward and directory_complete and not documents:
        issues.append('no_report_in_directory_window')
    statuses={d['status'] for d in details}
    errors=statuses & {'amount_difference','omitted_current_or_changed','supplier_conflict','supplier_missing_field',
                        'omitted_unchanged_confirmation','omitted_comparison_unknown_history'}
    # 同一文件多列或目录多个事件仍只计一个抽样单元。可确认漏收保留，同时另评严重性。
    if errors:
        result='confirmed_error'
    elif issues or statuses!={'matched'}:
        result='undetermined'
    else:
        result='matched'
    return dict(outcome=result, flags=sorted(statuses|set(issues)), details=details,
                material=bool(errors-{'omitted_unchanged_confirmation','omitted_comparison_unknown_history'}),
                further_review=bool(issues or errors or statuses-{'matched'}))


def pdf_record(settings, item, cache, existing, meters):
    import fitz
    key=(item['symbol'],item['announced_on'],item['announcement_id'])
    cached=existing.get(key)
    if cached:
        path=within_root(settings.warehouse,cached['file'])
        if sha256(path)!=cached['sha256']:
            raise ValueError('cached_pdf_integrity')
        item=item | {k:cached[k] for k in ('file','sha256','url')}
        meters['old_pdf_hits']+=1
    else:
        url=item['url']
        digest=hashlib.sha256(url.lower().encode()).hexdigest()
        path=cache/(digest+'.pdf')
        with exclusive_file_lock(cache/(digest+'.lock')):
            receipt=path.with_suffix('.json')
            if not receipt.exists():
                content,final=pdf_bytes(url,meters,cache)
                if not (content.startswith(b'%PDF') and b'%%EOF' in content[-2048:]):
                    raise ValueError('invalid_pdf_response')
                expected=hashlib.sha256(content).hexdigest()
                if path.exists() and sha256(path)!=expected:
                    raise ValueError('pdf_content_conflict')
                if not path.exists():
                    with path.open('xb') as out:
                        out.write(content)
                json_new(receipt,dict(url=url,final_url=final,received_at=utc_now(),sha256=expected))
            else:
                meters['new_cache_hits']+=1
            source=read(receipt)
            if source['url']!=url or sha256(path)!=source['sha256']:
                raise ValueError('cached_pdf_integrity')
        item=item | dict(file=path.relative_to(settings.warehouse).as_posix(),sha256=source['sha256'])
    if item['kind'] not in ('report','corrected_report'):
        return dict(item=item,status='correction_scope_unresolved',facts=[])
    with fitz.open(path) as pdf:
        _,codes=signature(pdf)
        if codes!=[item['symbol'][:6]]:
            return dict(item=item,status='issuer_code_conflict' if codes else 'issuer_unconfirmed',facts=[])
        diag={}
        facts=read_statements(pdf,item,core_fields=FIELDS,diagnostics=diag)
    return dict(item=item,status='read',facts=facts,diagnostics=diag)


def audit_packages(settings, frame_path):
    spec,release,reader,core,parts,_,_=inputs(settings)
    frame=read(frame_path)
    if frame['dependencies']['protocol']!=sha256(PLAN):
        raise ValueError('审计方案变动')
    deps=dict(frame=file_reference(settings,frame_path),implementation=sha256(__file__),
              parser=sha256(Path(__file__).with_name('financial_disclosure.py')),
              campaigns=release['campaign'],stress=release['acceptance'])
    root=settings.reports/'financial_exploration_audit_v1'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True)
    cache=root/'pdf'
    cache.mkdir(exist_ok=True)
    dest=root/'manifest.json'
    with exclusive_file_lock(root/'run.lock'):
        if dest.exists():
            for ref in read(dest)['packages']:
                reader.file(ref)
            return dest
        with duckdb.connect() as con:
            sample=con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(frame['outputs']['sample']))]).df()
            companies=sorted(set(sample.security_id))
            records=con.execute('SELECT security_id,report_period,stock_code,announced_on::DATE::VARCHAR AS supplier_day,'
                'version_id,if_adjusted,net_profit,operating_cashflow,total_assets FROM read_parquet(?) '
                'WHERE security_id IN (SELECT unnest(?)) ORDER BY 1,2,4,5',[parts,companies]).df()
        history={s:g.astype(object).where(g.notna(),None).to_dict('records') for s,g in records.groupby('security_id')}
        catalogs,existing={},{}
        for issuer in reader.json(release['campaign'])['issuers']:
            inv=reader.json(issuer['inventory'])
            if inv.get('catalog'):
                catalogs[issuer['symbol']]=reader.json(inv['catalog'])
            for d in inv['documents']:
                if d.get('sha256'):
                    existing[d['symbol'],d['announced_on'],d['announcement_id']]=d
        paused=set()
        guard=threading.Lock()
        def one(p):
            out=root/p['package_id']
            out.mkdir(exist_ok=True)
            final=out/'result.json'
            if final.is_file():
                return file_reference(settings,final)
            meters=Counter()
            documents,inventory,failures=[],[],[]
            for code in p['codes']:
                config={'disclosure_from':p['window_start'],'disclosure_to':p['window_end']}
                host=code[-2:]
                try:
                    catalog_path=out/(code+'-directory.json')
                    if not catalog_path.exists():
                        if code in catalogs:
                            cat=catalogs[code]
                            entries=[a for a in cat['entries'] if p['window_start']<=a['announced_on']<=p['window_end']]
                            catalog=dict(entries=entries,source=cat['source'],origin='frozen_exchange_catalog')
                            meters['old_catalog_hits']+=1
                        else:
                            if host in paused:
                                raise PermissionError('exchange_host_paused')
                            catalog=exchange_directory(code,config,meters,classify_title)
                        json_new(catalog_path,catalog)
                    cat=read(catalog_path)
                    items=[]
                    for a in cat['entries']:
                        q,kind=classify_title(a['title'])
                        if kind in ('report','corrected_report','correction_notice','unassigned_correction'):
                            items.append(a | dict(quarter=q,kind=kind))
                    inventory.append(file_reference(settings,catalog_path))
                    target=[a for a in items if p['arm']=='reverse' or a['announced_on']==p['day']]
                    copies={}
                    if code.endswith('.SH') and any((code,a['announced_on'],a['announcement_id']) not in existing for a in target):
                        try:
                            copies=official_copies(code,target,config,out/'cninfo',meters,classify_title,read)
                        except (ValueError,PermissionError,requests.RequestException):
                            meters['secondary_directory_unavailable']+=1
                    for a in target:
                        try:
                            if not date_evidence(a):
                                raise ValueError('unverified_directory_date_or_url')
                            if (code,a['announced_on'],a['announcement_id']) not in existing:
                                if a['announcement_id'] in copies:
                                    a=a | dict(directory_url=a['url'],url=copies[a['announcement_id']]['url'])
                                elif code.endswith('.SZ') and str(a.get('publisher_id','')).isdigit():
                                    a=a | dict(directory_url=a['url'],url='https://static.cninfo.com.cn/finalpage/'
                                               +a['announced_on']+'/'+str(a['publisher_id'])+'.PDF')
                            documents.append(pdf_record(settings,a,cache,existing,meters))
                        except (ValueError,PermissionError,RuntimeError,IndexError,requests.RequestException) as exc:
                            documents.append(dict(item=a,status=safe_error(exc),facts=[]))
                except (ValueError,PermissionError,requests.RequestException) as exc:
                    failures.append(safe_error(exc))
                    if isinstance(exc,PermissionError):
                        with guard:
                            paused.add(host)
            h=history.get(p['security_id'],[])
            review=compare_package(p,documents,h,directory_complete=not failures)
            selected=[z for z in h if (z['supplier_day']==p['day'] and z['report_period']==p['period'])
                      or any(d['item']['announced_on']==z['supplier_day'] for d in documents)]
            json_new(final,dict(package={k:p[k] for k in ('package_id','arm','period','stock_code','security_id','day',
                'role','stratum','frame_n','draw_n','weight','probability','conditional_day_probability','window_start','window_end',
                'industry','board')},inventory=inventory,documents=documents,supplier=selected,review=review,
                directory_failures=failures,metrics=dict(meters),completed_at=utc_now()))
            return file_reference(settings,final)
        rows=sample.astype(object).where(sample.notna(),None).to_dict('records')
        with ThreadPoolExecutor(max_workers=3) as pool:
            refs=list(pool.map(one,rows))
        json_new(dest,dict(kind='financial_exploration_audit_v1',dependencies=deps,packages=refs))
    return dest


def safe_error(exc):
    message=str(exc)
    if isinstance(exc,(ValueError,PermissionError)) and message.replace('_','').isalnum():
        return message
    return type(exc).__name__
