"""Small, reviewed FI recipes over dated CSMAR facts. No spreadsheet formula evaluation."""
from datetime import date
from decimal import Decimal, InvalidOperation

from .csmar_pit import parse_day, reconstruct
from .financial_factors import available_time


class Unavailable(ValueError):
    pass


def decimal_value(value):
    try:
        n=Decimal(str(value))
    except (InvalidOperation,ValueError):
        return None
    return n if n.is_finite() else None


def prior(period):
    return period.replace(year=period.year-1)


def dependencies(spec, period):
    """The returned order also specifies the formula arguments."""
    terms=spec['terms']
    formula=spec['formula']
    if formula.startswith('growth_yoy'):
        return [(terms[0],period),(terms[0],prior(period))]
    if formula in ('ttm_mean','ttm_ratio'):
        flow=[(terms[0],period)]
        if period.month!=12:
            flow.extend([(terms[0],date(period.year-1,12,31)),(terms[0],prior(period))])
        denom=[(terms[1],period)]
        if formula=='ttm_mean':
            denom.append((terms[1],prior(period)))
        return flow+denom
    return [(term,period) for term in terms]


def compute(spec, period, values):
    formula=spec['formula']
    if formula=='gross_margin':
        num,den=values[0]-values[1],values[0]
    elif formula.startswith('growth_yoy'):
        num=values[0]-values[1]
        den=abs(values[1]) if formula=='growth_yoy_abs' else values[1]
    elif formula in ('ttm_mean','ttm_ratio'):
        nf=1 if period.month==12 else 3
        num=values[0] if nf==1 else values[0]+values[1]-values[2]
        den=sum(values[nf:])/len(values[nf:])
    elif formula=='ratio':
        num,den=values
    else:
        raise Unavailable('unreviewed_formula')
    if den==0 or (spec['denominator']=='positive' and den<0):
        raise Unavailable('zero_or_disallowed_negative_denominator')
    if spec.get('nonnegative_numerator') and num<0:
        raise Unavailable('negative_numerator_outside_source_definition')
    return num/den


def actual_release(period, region, reports, scheduled):
    suffix={(3,31):'1',(6,30):'2',(9,30):'3',(12,31):'4'}.get((period.month,period.day))
    if suffix is None:
        return None,'opening_or_nonquarter',[]
    relevant=[r for r in reports if r['Sctcd']==region]
    rows=[(r,'Annodt') for r in relevant if r['Reptyp']==suffix]
    rows.extend((r,'Actudt') for r in scheduled if r['Sctcd']==region)
    evidence=[dict(table='IAR_Rept' if col=='Annodt' else 'IAR_Forecdt',field=col,
                   member=r['src_member'],offset=r['src_start'],day=r[col]) for r,col in rows if r[col]]
    days={parse_day(v['day']) for v in evidence}
    valid=sorted(d for d in days if d and d>=period)
    if not valid:
        return None,'missing_or_invalid_actual_publication',evidence
    if len(days)!=1 or len(valid)!=1 or (relevant and not any(r['Reptyp']==suffix for r in relevant)):
        return valid[0],'actual_publication_conflict',evidence
    return valid[0],None,evidence


def subject_events(events, table, code, name, first):
    obj={'FS_Combas':'1','FS_Comins':'2','FS_Comscfd':'3'}[table]
    changes=[]
    for r in events:
        if r['state_role'] in ('B','C','D'):
            continue
        candidate=(r['AccountingSubjectCode']==code or
                   (r['ReportObject']==obj and r['AccountingSubject']==name))
        unidentified=(not r['AccountingSubjectCode'] and not r['AccountingSubject']
                      and r['ReportObject'] in (obj,None))
        if not candidate and not unidentified:
            continue
        ok=(r['state_role']=='A' and r['ReportObject']==obj and r['AccountingSubjectCode']==code and
            r['AccountingSubject']==name and r['CorrectionDescription']=='1' and r['SubjectType'] in ('1','2')
            and r['link_status'] in ('matched_id','matched_composite') and
            r['amount_status'] in ('exact','within_display_precision','adjustment_missing')
            and r['original_notice_day'] in (None,first))
        changes.append(dict(day=r['event_day'],compatible=ok,before=r['before_yuan'],after=r['after_yuan'],
                            member=r['src_member'],offset=r['src_start']))
    return changes


def field_value(row, term, info, period, stamp, first, changes, official):
    table,code,_=info
    dates=[parse_day(d.strip()) for d in (row['DeclareDate'] or '').split(',') if d.strip()]
    if None in dates:
        raise Unavailable('invalid_correction_date')
    value=reconstruct(period=period,at=stamp,first_day=first,latest=row[code],changes=changes,
                      amount_basis='comparable_closing_or_ytd',correction_dates=dates,
                      supplier_no_change=row['IfCorrect']=='0')
    if value['value'] is None:
        raise Unavailable(value['reasons'][0])
    number=decimal_value(value['value'])
    active=[r for r in official if r['role'] in ('original_close','restated_close','dated_close_as_presented')
            and r['balance_date']==period.isoformat() and available_time(r['day'])<=stamp]
    if term=='assets' and active:
        last=max(r['day'] for r in active)
        known={decimal_value(r['amount_cny']) for r in active if r['day']==last}
        if known!={number}:
            raise Unavailable('official_closing_evidence_disagrees')
    visible=[dict(day=str(c['day']),member=c['member'],offset=c['offset'])
             for c in changes if c['day'] and available_time(c['day'])<=stamp]
    return dict(term=term,table=table,field=code,period=period.isoformat(),value=number,
                final=decimal_value(row[code]),source_member=row['src_member'],source_offset=row['src_start'],
                first_disclosure=str(first),public_day=value['public_day'],events=visible,
                version_path=value['status'])
