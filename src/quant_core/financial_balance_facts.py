"""An evidence-side extension of field facts for balance date, column and measurement basis.

It never changes a supplier version, the v3 ledger, or the frozen feature or model admission.
"""
from datetime import date, timedelta
from decimal import Decimal
import re

from .financial_disclosure import compact
from .financial_filing_campaign import date_evidence
from .financial_filing_subjects import signature
from .financial_page_checks import SCALE
from .financial_repair_pages import DATED


CLOSE = {'original_close', 'restated_close', 'dated_close_as_presented'}
UNIT = re.compile(r'(?:金额|货币)?单位(?:[:：]|均为|为)(?:人民币)?(百万元|万元|千元|元)')
NUMBER = re.compile(r'(?<![\d.,])-?\d[\d,]*(?:\.\d+)?')
DAY = r'(20\d\d)年0?(\d{1,2})月0?(\d{1,2})日'


def contract(f):
    end = f['period'][:4]+'-12-31'
    required_basis='explicitly_restated' if f['role']=='restated_close' else 'as_presented_in_named_statement'
    return (f['field']=='total_assets' and f['period'].endswith('q4') and
            f['balance_date']==end and f['role'] in CLOSE and f['scope']=='consolidated' and
            f['currency']=='CNY' and f['unit'] in SCALE and f['period_basis']=='instant' and
            f['basis']==required_basis and f['proof']=='documented' and f['page']>0 and
            bool(re.fullmatch(r'[0-9a-f]{64}',f['pdf_sha256'])))


def fact(sid, period, day, role, balance_date, amount, unit, scope, currency, basis, item, page,
         header_page, header, column, received_at=None, proof='documented'):
    original = str(amount).replace(',','')
    value = Decimal(original)
    scale = Decimal(SCALE[unit])
    quantum=Decimal(1).scaleb(value.as_tuple().exponent)*scale
    return dict(security_id=sid, field='total_assets',period=period, balance_date=balance_date, role=role,
                amount_cny=str(value*scale), original_amount=original, unit=unit, scope=scope,
                display_quantum_cny=str(quantum),
                currency=currency,period_basis='instant', basis=basis, proof=proof, column=column,
                day=day, usable_from=(date.fromisoformat(day)+timedelta(days=1)).isoformat()+'T00:00:00+08:00',
                pdf_sha256=item['sha256'],source_url=item['url'], title=item['title'], source_type='official_filing',
                filing_period=item['quarter'],page=page,header_page=header_page,header=header,
                received_at=received_at, time_evidence='historical_reconstruction_not_contemporaneous_receipt')


def compatible_amount(left,right):
    a,b=Decimal(left['amount_cny']),Decimal(right['amount_cny'])
    # One more precise printed value must fall within the less precise value's rounding interval.
    # Equally precise, different printed amounts are not a same-value confirmation.
    return a==b or (left['display_quantum_cny']!=right['display_quantum_cny'] and
        abs(a-b)<max(Decimal(left['display_quantum_cny']),Decimal(right['display_quantum_cny']))/2)


def close_asof(facts, signal_day):
    """One issuer and fiscal year. No intraday assumption; a later date can never erase an earlier answer."""
    keys={(f['security_id'],f['period']) for f in facts}
    if len(keys)>1:
        raise ValueError('mixed issuer or fiscal period')
    days={}
    for f in facts:
        if f['day']<signal_day and f['role'] in CLOSE and f['balance_date']==f['period'][:4]+'-12-31':
            days.setdefault(f['day'],[]).append(f)
    active=None
    for day, group in sorted(days.items()):
        valid=[f for f in group if contract(f)]
        if not valid:
            continue  # parent/unknown scope cannot update a known consolidated fact
        f=min(valid,key=lambda x:(Decimal(x['display_quantum_cny']),x['role']!='restated_close',x['pdf_sha256'],x['page']))
        if any(not compatible_amount(f,other) for other in valid):
            active='same_day_close_conflict'
            continue
        if isinstance(active,dict) and compatible_amount(active,f):
            continue
        if active is not None and f['role']!='restated_close':
            active='changed_close_without_revision_link'
        else:
            active=f
    return active


def column_dates(lines, width, q):
    """Allow an explicit date vector, split year/day rows, or current '期末余额' with a named report date."""
    def iso(y,m,d):
        return date(int(y),int(m),int(d)).isoformat()
    for i,line in enumerate(lines):
        ds=re.findall(DAY,line)
        if len(ds)==width:
            return [iso(*d) for d in ds]
        ys=re.findall(r'(20\d\d)年',line)
        if len(ys)==width and i+1<len(lines):
            md=re.findall(r'(\d{1,2})月(\d{1,2})日',lines[i+1])
            if len(md)==width:
                return [iso(y,*d) for y,d in zip(ys,md)]
        if width==2 and '期末余额期初余额' in line:
            end=date(int(q[:4]),12,31).isoformat()
            if q.endswith('q4') and any([iso(*d) for d in re.findall(DAY,l)]==[end] for l in lines[:i]):
                return [end,None]   # 期初不是上年末
    return None


def restated_column(page, target_date):
    """A caption anywhere on the page is not sufficient; locate it under the target date alone."""
    dates=[]; captions=[]
    for block in page.get_text('dict')['blocks']:
        for row in block.get('lines',[]):
            line=compact(''.join(s['text'] for s in row['spans']))
            match=DATED.fullmatch(line)
            if match:
                dates.append((date(*map(int,match.groups())).isoformat(),row['bbox']))
            if line in ('经重述','(经重述)'):
                captions.append(row['bbox'])
    matches=[]
    for box in captions:
        mid=(box[0]+box[2])/2
        under=[(d,b) for d,b in dates if b[0]<=mid<=b[2] and 0<=box[1]-b[3]<=18]
        if len(under)==1 and under[0][0]==target_date:
            matches.append(dict(date_box=list(under[0][1]),caption_box=list(box),caption='经重述'))
    return matches[0] if len(matches)==1 else None


def located(pdf, item, loc, target, received_at):
    """Check the preregistered case's located original table; the locator alone admits nothing."""
    code,name,q,h,p,col,width,heading,currency_page=loc
    fail=lambda r:dict(status=r,title=item['title'],day=item['announced_on'],pdf_sha256=item['sha256'])
    if not date_evidence(item) or item['symbol']!=code or item['quarter']!=q:
        return fail('catalog_or_period_mismatch')
    if p>len(pdf) or h>p:
        return fail('page_missing')
    names,codes=signature(pdf)
    if (codes and codes!=[code[:6]]) or (names and compact(name) not in names):
        return fail('issuer_cover_mismatch')
    cover=compact(pdf[0].get_text())
    audit=compact(''.join(pdf[i].get_text(sort=True) for i in range(max(0,h-7),h-1)))
    if compact(name) not in cover and not re.search(re.escape(compact(name))+r'(?:的)?全体股东',audit):
        return fail('issuer_cover_mismatch')
    source=[compact(l) for l in pdf[h-1].get_text(sort=True).splitlines() if l.strip()]
    hits=[i for i,l in enumerate(source) if re.sub(r'^\d+[、.]','',l)==heading]
    if len(hits)!=1:
        return fail('table_scope_unresolved')
    lines=source[hits[0]+1:hits[0]+15]
    dates=column_dates(lines,width,q)
    if dates is None or dates[col]!=target[:4]+'-12-31':
        return fail('balance_date_unresolved')
    snippet=' '.join(lines)
    u=UNIT.search(snippet)
    if not u:
        return fail('unit_unresolved')
    active_text='\n'.join(pdf[n].get_text(sort=True) for n in range(h-1,p))
    active_text=active_text[active_text.find('资产负债表'):]
    if re.search(r'母公司资产负债表|本行资产负债表',compact(active_text.split('资产总计')[0])):
        return fail('subject_changed_before_row')
    rows=[l for l in pdf[p-1].get_text(sort=True).splitlines() if re.match(r'^\s*资产总计\s+',l)]
    if len(rows)!=1 or len(nums:=NUMBER.findall(rows[0]))!=width:
        return fail('row_width_or_amount_unknown')
    cny=('人民币' in snippet or bool(currency_page and re.search(
        r'记账本位币为人民币|财务报表以人民币列示',compact(pdf[currency_page-1].get_text(sort=True)))))
    role='original_close' if col==0 and q==target else 'dated_close_as_presented'
    f=fact(code,target,item['announced_on'],role,dates[col],nums[col],u[1],
           'consolidated' if heading=='合并资产负债表' else 'not_confirmed_as_consolidated',
           'CNY' if cny else 'unknown','as_presented_in_named_statement',item,p,h,snippet[:320],
           'current' if col==0 else 'comparative',received_at)
    return dict(status='documented' if contract(f) else 'scope_or_currency_unconfirmed',fact=f)
