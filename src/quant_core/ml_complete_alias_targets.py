"""Read-only review of component carriers missing from the verified issuer's filing queue."""
import hashlib
import json
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .financial_filing_campaign import date_evidence
from .identity_alias import ALIAS, OLD, SECURITY_ID
from .lake import sha256
from .ml_complete_filings import quarter_end
from .ml_coverage_queue import PERIODS, ROLES, SLOTS
from .ml_disclosure_evidence import public_rows
from .published_experiments import PublicationReader


def _artifact(folder, label, extension, body):
    digest = hashlib.sha256(body).hexdigest()
    path = folder / f'{label}-{digest}.{extension}'
    if not path.exists():
        with path.open('xb') as out:
            out.write(body)
    if sha256(path)!=digest:
        raise ValueError('Target review hash mismatch')
    return dict(path=path.name,sha256=digest)


def _bind_months(con, reader, parts, name, output):
    files = [str(reader.file(m['outputs'][output])) for m in parts]
    con.read_parquet(files).create_view(name)


def missing_alias_component_carriers(settings, pins, prior_links, output_directory):
    """Return the content-addressed target manifest, with dated field/role decisions alongside it.

    prior_links is the fixed Parquet path+SHA from the existing filing campaign, including when its
    overall receipt is still in progress. Only full regular reports matching this issuer are considered.
    """
    reader = PublicationReader(settings)
    panel = reader.json(pins['local_panel'])
    directory = reader.json(pins['directory'])
    if panel['dependencies']['baseline']!=pins['baseline'] or panel['dependencies']['evidence']!=pins['local']:
        raise ValueError('Alias review requires the supplied local panel and V8 baseline')
    all_docs = reader.json(directory['outputs']['directory'])['documents']
    docs = {fingerprint([d['symbol'],d['announced_on'],d['url']]):d for d in all_docs
            if d['symbol'] in (OLD,ALIAS) and d.get('kind')=='report' and quarter_end(d.get('quarter'))
            and date_evidence(d) and not any(t in d.get('title','') for t in ('摘要','英文','报告正文'))}
    months = [reader.json(m) for m in panel['months'].values()]
    targets,late,daily = [],[],[]
    with duckdb.connect(config={'threads':2,'memory_limit':'650MB'}) as con:
        con.read_parquet(str(reader.file(prior_links))).create_view('prior_links')
        already_linked = {v[0] for v in con.execute('SELECT DISTINCT id FROM prior_links WHERE stock_code IN (?,?)',
                                                    [OLD,ALIAS]).fetchall()}
        missing = {k:v for k,v in docs.items() if k not in already_linked}
        public_rows(con,[dict(id=k,code=v['symbol'],part=quarter_end(v['quarter']),pub=v['announced_on'])
                         for k,v in missing.items()],'carrier',dict(id='VARCHAR',code='VARCHAR',part='DATE',pub='DATE'))
        _bind_months(con,reader,months,'financial_inputs','financial_inputs')
        _bind_months(con,reader,months,'local_delta','amount_delta')
        _bind_months(con,reader,months,'gaps','gap_decisions')
        last_signal = con.execute('SELECT max(trade_date::DATE) FROM financial_inputs WHERE security_id=?',
                                  [SECURITY_ID]).fetchall()[0][0]
        slots = []
        for factor,roles in SLOTS.items():
            for role in roles:
                term,offset = ROLES[role]
                amount = 'cash_net' if factor=='cash_profit' and role=='net0' else role
                slots.append(f"('{factor}','{role}','{term}',{PERIODS[offset]},d.{amount})")
        # The amount_delta is the actual published snapshot of the roles on new-main rows.
        # Stop if this specific candidate has no matching component snapshot.
        con.execute(f"""CREATE TEMP TABLE audited AS SELECT b.id,b.code,f.report_period,b.part,x.term,x.role,
                x.factor,f.trade_date::DATE trade_date,f.price_volume_valid AS eligible,x.amount,d.ord
            FROM (SELECT * FROM financial_inputs WHERE security_id=?) f
            LEFT JOIN local_delta d ON (f.security_id,f.trade_date,f.report_period)=(d.security_id,d.trade_date,d.report_period)
            CROSS JOIN LATERAL(VALUES {','.join(slots).replace('report_period','f.report_period')}) x(factor,role,term,part,amount)
            JOIN gaps g ON (g.security_id,g.stock_code,g.trade_date,g.factor)=(f.security_id,f.stock_code,f.trade_date,x.factor)
            JOIN carrier b ON x.part=b.part AND b.pub<f.trade_date::DATE
            WHERE g.disposition<>'recovered' AND f.first_disclosure<f.trade_date::DATE
              AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250
              AND (month(f.report_period)<>12 OR x.role NOT IN ('parent4','net4','parent_fy','net_fy'))""",[SECURITY_ID])
        if con.execute('SELECT count(*) FROM audited WHERE ord IS NULL').fetchall()[0][0]:
            raise ValueError('Candidate is missing its frozen local component snapshot')
        for did,doc in sorted(missing.items(),key=lambda x:quarter_end(x[1]['quarter'])):
            part = str(quarter_end(doc['quarter']))
            pub = doc['announced_on']
            if pub>=str(last_signal):
                late.append(dict(code=doc['symbol'],part=part,pub=pub,url=doc['url'],reason='published_on_last_frozen_signal'
                                 if pub==str(last_signal) else 'published_after_the_frozen_window'))
                continue
            details = con.execute("""SELECT report_period,term,role,factor,count(*),count_if(eligible),
                count_if(amount IS NULL),count_if(amount IS NULL AND eligible),count_if(amount IS NOT NULL)
                FROM audited WHERE id=? GROUP BY 1,2,3,4 ORDER BY 1,2,3,4""",[did]).fetchall()
            fields = []
            for main,term,lo,hi,n,e,w,ok in con.execute("""SELECT report_period,term,min(trade_date),max(trade_date),
                    count(DISTINCT trade_date),count(DISTINCT trade_date) FILTER(WHERE eligible),
                    count(DISTINCT trade_date) FILTER(WHERE amount IS NULL),
                    count(DISTINCT trade_date) FILTER(WHERE amount IS NOT NULL)
                    FROM audited WHERE id=? GROUP BY 1,2 ORDER BY 1,2""",[did]).fetchall():
                roles = [dict(role=role,factor=factor,days=days,price_volume_days=elig,missing=miss,
                              price_volume_missing=eligible_miss,already_known=known)
                         for period,t,role,factor,days,elig,miss,eligible_miss,known in details if period==main and t==term]
                fields.append(dict(report_period=str(main),term=term,lo=str(lo),hi=str(hi),days=n,eligible=e,
                                   outstanding=w,already_known=ok,details=roles))
            if fields:
                targets.append(dict(security_id=doc['symbol'],stable_id=SECURITY_ID,part=part,pub=pub,doc_id=did,
                                    state='add_missing_component_carrier',documents=[doc],fields=fields))
        for did,code,main,part,term,role,factor,day,eligible,absent in con.execute("""SELECT id,code,report_period,
                part,term,role,factor,trade_date,eligible,amount IS NULL FROM audited
                ORDER BY id,report_period,term,role,factor,trade_date""").fetchall():
            daily.append(dict(id=did,security_id=SECURITY_ID,stock_code=code,report_period=str(main),part=str(part),
                              term=term,role=role,factor=factor,trade_date=str(day),eligible=eligible,
                              local_state='missing' if absent else 'covered'))
    folder = Path(output_directory)
    folder.mkdir(exist_ok=True,parents=True)
    daily_json = ''.join(json.dumps(v,sort_keys=True,separators=(',',':'))+'\n' for v in daily)
    details_ref = _artifact(folder,'field-days','jsonl',daily_json.encode('utf-8'))
    bundle = dict(version='ml_complete_v9_alias_component_supplement',baseline=pins['baseline'],
                  local_panel=pins['local_panel'],local_evidence=pins['local'],plan=pins['plan'],market=pins['market'],
                  directory=pins['directory'],prior_links=prior_links,targets=targets,requests=[],
                  late_exclusions=late,daily_audit=details_ref)
    data = (json.dumps(bundle,ensure_ascii=False,sort_keys=True,indent=2)+'\n').encode('utf-8')
    return _artifact(folder,'targets','json',data)
