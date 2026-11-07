"""Trace observed annual cells through the original PIT and factor engines. No labels, orders or returns."""
from collections import defaultdict
from copy import copy
from datetime import date, timedelta
from decimal import Decimal
from itertools import groupby
import math

import pandas as pd

from .financial_balance_facts import CLOSE, close_asof, contract
from .financial_exploration import FIELDS, PAIR
from .financial_exploration_dataset import process_day
from .financial_factors import FinancialState, Missing, MAX_REPORT_AGE
from .financial_page_checks import SCALE


def materially_different(native, f):
    if native is None:
        return False
    # Historical old receipts sometimes lost the last printed decimal; use a conservative bound there.
    tol=Decimal('.011') if f['unit']=='元' else Decimal(SCALE[f['unit']])/2
    return abs(Decimal(str(native))-Decimal(f['amount_cny']))>tol


def evaluate(state,q,factor):
    used={}
    try:
        value=state.calculate(factor,q,used)
        return (value,'valid',used) if math.isfinite(value) else (None,'nonfinite_factor',used)
    except Missing as exc:
        return None,str(exc),used


def apply_document(row, current, witnessed, proof):
    """Only substitute for a *dated* contradiction in the same unchanged native amount stream.

    A different later native value needs its own evidence. Retrospective matching never calls this gate.
    """
    if not isinstance(proof,dict) or row is None or not witnessed or not materially_different(row[4],proof):
        return False
    if row[6] or row[8] or not row[7] or not row[10]:  # date, conflict, balance and supplier scope
        return False
    if isinstance(current,str) and not current.startswith(('documented_','sample_field_discrepancy',
            'comparative_close_basis_unresolved','official_supplier_disagreement','supplier_omitted_official_field')):
        return False
    return isinstance(current,(str,tuple))


def exposure_events(con,field_path,cases,facts):
    targets={(c['security_id'],c['period']) for c in cases if c['field']=='total_assets'}
    proofs=defaultdict(list)
    bad=defaultdict(set)
    for f in facts:
        key=f['security_id'],f['period']
        if key in targets: proofs[key].append(f)
    for c in cases:
        k=c['security_id'],c['period']
        if k not in targets: continue
        vals=c['supplier_values'] or c['last_prior_values']
        bad[k].update(float(v) for v in vals if v is not None and abs(v-c['original_cny'])>.011)
    qs={str(p).lower():p for p in pd.period_range('2018q1','2026q3',freq='Q')}
    sql="""SELECT security_id,report_period,day,field,native_value,supplier_versions IS NOT NULL,
        bad_date,balance_ok,same_day_conflict,partial,supported,field_guard,strict_status,strict_value,strict_proof
        FROM read_parquet(?) WHERE security_id IN (SELECT unnest(?)) ORDER BY security_id,day,report_period,field"""
    rows=con.execute(sql,[str(field_path),sorted({k[0] for k in targets})]).fetchall()
    events=[];raw_audit=[]
    for sid,issuer in groupby(rows,key=lambda r:r[0]):
        timeline={d:list(v) for d,v in groupby(issuer,key=lambda r:r[2])}
        keys=sorted(k for k in targets if k[0]==sid)
        states={c:FinancialState(fields=FIELDS) for c in ('supplier','tiered')}
        last={}; seen_bad={}; previous={}; counter=defaultdict(int)
        days=set(timeline)|{date.fromisoformat(f['day']) for k in keys for f in proofs[k] if contract(f)}
        for day in sorted(days):
            when=day.isoformat()
            batch=timeline.get(day,[])
            if batch: process_day(states,batch,qs)
            for row in batch:
                k=sid,row[1]
                if k not in targets or row[3]!='total_assets' or not row[5]: continue
                # Record identity of a native span, even when a value disappears and later returns.
                if k not in last or last[k][4]!=row[4] or row[8] or last[k][8]:
                    counter[k]+=1
                last[k]=row
            if not states['supplier'].periods: continue
            base=states['supplier']; latest=max(base.periods)
            shadow=copy(base); shadow.periods=base.periods.copy()
            exposure={}; retrospective={}; blocked={}; lineage={}
            for k in keys:
                q=qs[k[1]]; rr=last.get(k);v=None if rr is None else rr[4]
                active=close_asof(proofs[k],(day+timedelta(days=1)).isoformat())
                official_day=any(f['day']==when and contract(f) for f in proofs[k])
                if official_day:
                    seen_bad[k]=(counter[k] if isinstance(active,dict) and materially_different(v,active) else None)
                witnessed=(counter[k]>0 and counter[k]==seen_bad.get(k))
                cur=base.periods.get(q,{}).get('total_assets')
                known=isinstance(active,dict) and witnessed and materially_different(v,active)
                exposure[k]=bool(isinstance(cur,tuple) and known and cur[0]==v)
                retrospective[k]=bool(isinstance(cur,tuple) and cur[0] in bad[k] and not known and
                    (not isinstance(active,dict) or materially_different(cur[0],active)))
                blocked[k]=bool(known and isinstance(cur,str))
                if cur is not None and apply_document(rr,cur,witnessed,active):
                    shadow.periods[q]=base.periods[q].copy()
                    shadow.periods[q]['total_assets']=(float(active['amount_cny']),dict(key=active['pdf_sha256']+':'+str(active['page']),
                        tier='official_diagnostic',report_period=k[1],day=active['day']))
                elif q in base.periods and isinstance(active,str) and (official_day or previous.get(k)==active):
                    shadow.periods[q]=base.periods[q].copy(); shadow.periods[q]['total_assets']=active
                previous[k]=active if isinstance(active,str) else None
                if known: lineage[k[1]]=active['pdf_sha256']+':'+str(active['page'])
                if rr is not None and (rr[2]==day or official_day):
                    raw_audit.append(dict(security_id=sid,period=k[1],day=when,supplier_day=str(rr[2]),
                        native=v,status=('dated_disagreement' if known else 'ambiguous_revision' if isinstance(active,str)
                             else 'same_display_amount' if isinstance(active,dict) and v is not None and not materially_different(v,active)
                             else 'no_comparable_contemporaneous_witness'),guard=rr[11],official_page=active['page']
                             if isinstance(active,dict) else None,official_hash=active['pdf_sha256'] if isinstance(active,dict) else None))
            out=dict(security_id=sid,day=day,report_period=str(latest).lower(),report_end=latest.end_time.date(),
                     b_selected=any(exposure.values()),b_prior_pattern=any(retrospective.values()),b_held=any(blocked.values()),
                     known_periods='|'.join(k[1] for k in keys if exposure[k]),possible_periods='|'.join(k[1] for k in keys if retrospective[k]),
                     source_documents='|'.join(k+':'+s for k,s in lineage.items()))
            for label,factor in zip(('profit','cash'),PAIR):
                old,status,used=evaluate(base,latest,factor)
                new,reason,after=evaluate(shadow,latest,factor)
                actual={p.lower() for f,p in used if f=='total_assets'}
                slots=(str(latest).lower(),str(latest-4).lower())
                out.update({label+'_old':old,label+'_old_status':status,label+'_new':new,label+'_new_status':reason,
                        label+'_used_bad':any(exposure[k] and k[1] in actual for k in keys),
                        label+'_used_prior_pattern':any(retrospective[k] and k[1] in actual for k in keys),
                        label+'_required_held':any(blocked[k] and k[1] in slots for k in keys),
                        label+'_old_sources':'|'.join(p['key'] for p in used.values()),
                        label+'_new_sources':'|'.join(p['key'] for p in after.values())})
            events.append(out)
    return pd.DataFrame(events),raw_audit


def apply_age(value,status,age):
    if age>MAX_REPORT_AGE and status=='valid': return None,'stale_report'
    return value,status
