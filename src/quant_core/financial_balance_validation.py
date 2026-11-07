"""Independent acceptance: verify frozen universes, immutable inputs and changed factor arithmetic."""
from collections import Counter
from datetime import date, timedelta
import math

import pandas as pd

from .config import PROJECT_ROOT
from .financial_balance_facts import CLOSE,contract
from .financial_filing_subjects import read


def protect(reader, old, repair, tested):
    counts={}
    for name in ('financial_release_v1.json','financial_release_v2.json','financial_release_v3.json'):
        release=read(PROJECT_ROOT/'config'/name)
        refs=[v for v in release.values() if isinstance(v,dict) and {'path','sha256'}<=v.keys()]
        for k in ('core','mart'):
            doc=reader.json(release[k])
            refs.extend(v for v in (*doc.values(),*doc.get('partitions',[]),*doc.get('outputs',{}).values())
                        if isinstance(v,dict) and {'path','sha256'}<=v.keys())
        for ref in refs: reader.file(ref)
        counts[name]=len({r['path'] for r in refs})
    for name,release in [('exploration_v1',old),('frozen_repair_v2',repair),('known_holds_v2',tested)]:
        core=reader.json(release['core']);mart=reader.json(release['dataset'])
        refs=[*core['outputs'].values(),*mart['outputs'].values(),*mart['months'].values()]
        for ref in refs: reader.file(ref)
        counts[name]=len({r['path'] for r in refs})
    return counts


def identical_keys(con, reader, first, second):
    if sorted(first['months'])!=sorted(second['months']) or len(first['months'])!=70:
        raise ValueError('different month set')
    for month,ref in first['months'].items():
        for k,r in [('a',ref),('b',second['months'][month])]:
            con.read_parquet(str(reader.file(r))).project(
                'security_id,stock_code,trade_date,feature_available_at,earliest_decision_at,price_volume_valid,stage').create_view(k,replace=True)
        if con.execute('SELECT EXISTS((SELECT * FROM a EXCEPT ALL SELECT * FROM b) UNION ALL '
                       '(SELECT * FROM b EXCEPT ALL SELECT * FROM a))').fetchone()[0]:
            raise ValueError('candidate key, decision time, or price-volume eligibility changed: '+month)


def verify_changes(con,field_path,facts,changes):
    # Look up every amount through the saved provenance; do not invoke FinancialState.calculate here.
    rows=con.execute("""SELECT security_id,report_period,field,day,native_value FROM read_parquet(?)
        WHERE security_id IN (SELECT unnest(?))""",[str(field_path),sorted({r['security_id'] for r in changes})]).fetchall() if changes else []
    native={(s,q,f,str(d)):v for s,q,f,d,v in rows}
    checked=Counter(); max_error=0.
    for r in changes:
        sid=r['security_id']; signal=str(r['trade_date'])[:10]
        q=pd.Period(r['report_period'],freq='Q')
        if r['report_age_days']>183: raise ValueError('stale changed value')
        for label,flow in (('profit','net_profit'),('cash','operating_cashflow')):
            for lane in ('old','new'):
                val=r[label+'_'+lane]
                if pd.isna(val): continue
                keys=r[label+'_'+lane+'_sources'].split('|')
                terms=[(str(q).lower(),flow)]
                if q.quarter!=4:
                    terms += [(str(q-q.quarter).lower(),flow),(str(q-4).lower(),flow)]
                terms += [(str(q).lower(),'total_assets'),(str(q-4).lower(),'total_assets')]
                if len(keys)!=len(terms): raise ValueError('missing or extra TTM component')
                amounts=[]
                for key,(quarter,field) in zip(keys,terms):
                    if '/' in key:
                        kq,kf,d=key.split('/')
                        if (kq,kf)!=(quarter,field) or d>=signal: raise ValueError('misdated native component')
                        x=native[sid,kq,kf,d]
                    else:
                        digest,page=key.split(':')
                        match=[f for f in facts if f['security_id']==sid and f['period']==quarter and
                               f['field']==field and f['pdf_sha256']==digest and str(f['page'])==page and
                               f['day']<signal and contract(f)]
                        if len({float(f['amount_cny']) for f in match})!=1: raise ValueError('misdated or ambiguous official close')
                        x=float(match[0]['amount_cny'])
                    amounts.append(x)
                numerator=amounts[0] if q.quarter==4 else amounts[1]+amounts[0]-amounts[2]
                expected=2*numerator/(amounts[-1]+amounts[-2])
                err=abs(expected-val);max_error=max(max_error,err)
                if not math.isclose(expected,val,rel_tol=1e-12,abs_tol=1e-14): raise ValueError('different independent factor calculation')
                checked[lane+'_'+label]+=1
    return dict(nonnull_values=dict(checked),max_abs_error=max_error,changed_keys=len(changes))
