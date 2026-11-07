"""Target an issuer's published offering/financial attachment only on a sampled supplier disclosure day."""
from collections import Counter
import re

import requests

from .config import within_root
from .financial_disclosure import compact
from .financial_exploration_audit import pdf_record, safe_error
from .financial_filing_campaign import date_evidence
from .financial_repair_pages import instrument, dated_cells
from .lake import sha256

KINDS=('financial_review_attachment','formal_issuance','published_prospectus_intent')


def offering_evidence(settings, package, entries, cache):
    candidates=[e for e in entries if e['announced_on']==package['day'] and instrument(e['title']) in KINDS]
    if not candidates:
        return [],{}
    ordered=sorted(candidates,key=lambda i:(KINDS.index(instrument(i['title'])),i['title'],i['announcement_id']))
    out=[];meter=Counter()
    for j,i in enumerate(ordered):
        rec=dict(title=i['title'],instrument=instrument(i['title']),source=i['url'],day=i['announced_on'])
        if j>0:
            out.append(rec|dict(status='catalog_only_not_selected'));continue
        if not date_evidence(i):
            out.append(rec|dict(status='unverified_directory_date_or_url'));continue
        if i['symbol'].endswith('.SZ') and str(i.get('publisher_id','')).isdigit():
            i=i|dict(url='https://static.cninfo.com.cn/finalpage/'+i['announced_on']+'/'+str(i['publisher_id'])+'.PDF')
        try:
            resource=pdf_record(settings,i|dict(kind='offering_original'),cache,{},meter)['item']
            import fitz
            path=within_root(settings.warehouse,resource['file'])
            if sha256(path)!=resource['sha256']:
                raise ValueError('pdf_content_conflict')
            with fitz.open(path) as pdf:
                pages=[p.get_text(sort=True) for p in pdf]
            head=compact(''.join(pages[:3]))
            # This is a public document about the issuer on the date, not automatically a three-statement match.
            label={'published_prospectus_intent':'招股意向书','formal_issuance':'(?:招股说明书|上市公告书)',
                   'financial_review_attachment':'(?:审阅报告|审计报告)'}[rec['instrument']]
            yt=package['period'][:4]
            hits=[n for n,t in enumerate(pages,1) if yt+'年' in compact(t) and ('合并资产负债表' in compact(t) or '合并利润表' in compact(t))]
            out.append(rec|dict(status='dated_issuer_document' if re.search(label,head) else 'document_type_unconfirmed',
                document=dict(path=resource['file'],sha256=resource['sha256']),potential_statement_pages=hits,
                matched_fields=[],note='Multiple-period IPO columns require independent dated scope and signed amount comparisons.'))
        except (ValueError,RuntimeError,PermissionError,requests.RequestException) as exc:
            out.append(rec|dict(status=safe_error(exc)))
    return out,dict(meter)

