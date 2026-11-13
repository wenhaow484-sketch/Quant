"""Attach a dated printed field to the single documented 300114/302132 issuer identity."""
from .identity_alias import ALIAS, EFFECTIVE, OFFICIAL_SHA, OFFICIAL_URL, OLD, SECURITY_ID
from .ml_complete_queue import bind_ref
from .style_coverage_sources import bind


def verify_candidate_identity(con, reader, pins):
    market = reader.json(pins['market'])
    if market['dependencies']['official'] != OFFICIAL_SHA or market['dependencies']['plan'] != pins['plan']:
        raise ValueError('Alias evidence belongs to a different transition or queue')
    resolutions = market['statistics']['resolution']
    transition = reader.json(resolutions[EFFECTIVE[:7]])
    official = reader.json(transition['official_evidence'])
    if (official['old_code'],official['new_code'],official['effective_date'],official['same_issuer'],
            official['share_carryover'],official['source_url'],official['document']['sha256']) != (
            OLD,ALIAS,EFFECTIVE,True,True,OFFICIAL_URL,OFFICIAL_SHA):
        raise ValueError('Issuer transition or original PDF disagrees')
    reader.file(official['document'])
    baseline = reader.json(pins['baseline'])
    monthly = [reader.file(reader.json(m)['outputs']['model_features']) for m in baseline['months'].values()]
    bind(con,'alias_candidate_keys',monthly)
    bind_ref(con,reader,'alias_day_evidence',market['outputs']['market'])
    con.execute('CREATE OR REPLACE TEMP TABLE alias_resolved_month(period VARCHAR, sha VARCHAR)')
    for month,ref in resolutions.items():
        record = reader.json(ref)
        if (record['old_code'],record['alias_code'],record['security_id'],record['effective_date'],record['period'],
                record['official_evidence'])!=(OLD,ALIAS,SECURITY_ID,EFFECTIVE,month,transition['official_evidence']):
            raise ValueError('Month identity or evidence changed '+month)
        con.execute('INSERT INTO alias_resolved_month VALUES (?,?)',[month,ref['sha256']])
    check_days(con)


def check_days(con):
    # Daily trading identity must be single-valued through both sides of the change.
    # An announcement may fall on a non-trading day. Its own date determines its printed code.
    con.execute(f"""CREATE OR REPLACE TEMP TABLE issuer_days AS SELECT security_id,stock_code,trade_date::DATE AS day,
        price_volume_valid FROM alias_candidate_keys WHERE security_id='{SECURITY_ID}' OR stock_code IN ('{OLD}','{ALIAS}')""")
    conflict = con.execute(f"""SELECT day FROM issuer_days GROUP BY day HAVING count(*)<>1 OR
        bool_and(security_id='{SECURITY_ID}' AND stock_code=CASE WHEN day<DATE '{EFFECTIVE}'
            THEN '{OLD}' ELSE '{ALIAS}' END) IS NOT TRUE""").fetchall()
    missing = con.execute(f"""SELECT i.day FROM issuer_days i LEFT JOIN alias_resolved_month r
        ON r.period=strftime(i.day,'%Y-%m') LEFT JOIN alias_day_evidence d ON d.code=i.stock_code AND d.day=i.day
        WHERE i.day<DATE '{EFFECTIVE}' GROUP BY i.day HAVING count(d.day)<>1 OR
        bool_and(d.decision='verified_direct_cap_alias' AND d.identity_sha=r.sha) IS NOT TRUE""").fetchall()
    switch = con.execute(f"SELECT count(*) FROM issuer_days WHERE day=DATE '{EFFECTIVE}'").fetchall()[0][0]
    if conflict or missing or switch!=1:
        raise ValueError('Conflicting or missing frozen issuer-day identity')


def add_printed_aliases(con, reader, pins):
    """After the ordinary make_intervals pass, return whether the expanded candidates need a second pass.

    Only original codes admitted on their own terms can nominate a stable-ID candidate. The
    second pass applies stable-ID versions and guards; the earlier raw-code expiry remains binding.
    """
    if not con.execute(f"""SELECT count(*) FROM proofs WHERE sid IN ('{OLD}','{ALIAS}')
            AND starts_with(route,'printed_')""").fetchall()[0][0]:
        return False
    verify_candidate_identity(con,reader,pins)
    bind_ref(con,reader,'alias_filing_traces',reader.json(pins['filings'])['outputs']['traces'])
    return stage_printed_aliases(con)


def stage_printed_aliases(con):
    con.execute(f"""CREATE TEMP TABLE alias_printed_candidates AS
        SELECT p.sid raw_code,p.part,p.term,p.pub,p.amt,p.carrier,p.template,p.entity,p.route,p.received,
            p.witness AS original_witness,
            concat_ws('|',p.witness,'issuer_code='||p.sid,'issuer_pdf='||t.url,'identity_sha={OFFICIAL_SHA}') witness,
            least(p.last_day,
                (SELECT min(n.pub) FROM notices n WHERE n.Symbol IN ('{OLD[:6]}','{ALIAS[:6]}')
                     AND n.yr IN (year(p.part),year(p.carrier)) AND n.pub>p.pub),
                (SELECT min(n.pub) FROM new_revisions n WHERE n.sid IN ('{OLD}','{ALIAS}')
                     AND n.part IN(p.part,p.carrier) AND n.pub>p.pub),
                (SELECT min(b.pub) FROM bounds b WHERE b.sid IN ('{OLD}','{ALIAS}')
                     AND b.part=p.part AND b.term=p.term AND b.pub>p.pub)) cutoff,
            n.lo,n.hi
        FROM proofs p JOIN print9 d ON (p.sid,p.pub,p.part,p.term,p.amt,p.template,p.witness,p.carrier,p.route)=
            (d.sid,d.pub,d.part,d.term,d.amt,d.template,d.witness,d.carrier,d.route)
        JOIN alias_filing_traces t ON (t.id,t.sid,t.pub,t.sha)=(d.doc_id,d.sid,d.pub,split_part(d.witness,'@',1))
        JOIN target n ON (n.sid,n.part,n.term)=(p.sid,p.part,p.term)
        WHERE p.sid IN ('{OLD}','{ALIAS}') AND starts_with(p.route,'printed_') AND p.template='general_only'
          AND p.sid=CASE WHEN p.pub<DATE '{EFFECTIVE}' THEN '{OLD}' ELSE '{ALIAS}' END
          AND t.error IS NULL AND t.status='located_fields' AND t.url IS NOT NULL AND p.pub<n.hi
          AND NOT EXISTS (SELECT 1 FROM print9 x WHERE x.sid IN ('{OLD}','{ALIAS}')
              AND (x.part,x.term,x.pub)=(p.part,p.term,p.pub)
              AND (x.amt IS DISTINCT FROM p.amt OR x.template IS DISTINCT FROM p.template))
          AND NOT EXISTS (SELECT 1 FROM bounds b WHERE b.sid IN ('{OLD}','{ALIAS}')
              AND b.part=p.part AND b.term=p.term AND b.pub IS NULL)
          AND EXISTS (SELECT 1 FROM issuer_days i WHERE i.day BETWEEN n.lo AND n.hi AND i.day>p.pub
              AND (p.last_day IS NULL OR i.day<=p.last_day))""")
    if not con.execute('SELECT count(*) FROM alias_printed_candidates').fetchall()[0][0]:
        return False
    # Carry the frozen source-code interval forward. Every competing stable value is
    # still present in candidates and undergoes the normal same-day and version checks.
    con.execute(f"""INSERT INTO candidates SELECT DISTINCT '{SECURITY_ID}',part,term,pub,amt,carrier,template,entity,
        route,witness,received,cutoff FROM alias_printed_candidates WHERE cutoff IS NULL OR cutoff>pub""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE target AS SELECT sid,part,term,min(lo) lo,max(hi) hi FROM (
        SELECT * FROM target UNION ALL SELECT '{SECURITY_ID}',part,term,lo,hi FROM alias_printed_candidates)
        GROUP BY 1,2,3""").fetchall()
    return True
