"""Read-only reconstruction of component needs after a newly identified main report.

These are document-location opportunities, not accepted amounts or recovery claims.
"""
from .ml_coverage_queue import PERIODS, ROLES, SLOTS
from pathlib import Path

import duckdb

from .ml_complete_alias_targets import _artifact
from .ml_complete_filings import catalog, target_rows, quarter_end, V5
from .ml_complete_queue import bind_ref, read
from .published_experiments import PublicationReader
from .style_coverage_sources import bind

import json
import tempfile


def association_segments(con):
    """Collapse repeated roles/factors, then split on every calendar-day hole.

    Splitting a weekend is deliberately conservative: a segment can never bridge
    an excluded actual trading day, including disjoint disclosure-valid intervals.
    """
    con.execute('''CREATE TEMP TABLE new_association_days AS
        SELECT o.id,o.stock_code,o.report_period,o.kind,o.term,o.part,o.signal_day,
            bool_or(o.price_volume_valid) eligible,
            bool_or(o.price_volume_valid AND bit_count(o.mask)=1) joint
        FROM opportunities o WHERE NOT EXISTS(
            SELECT 1 FROM prior_links p WHERE (p.id,p.stock_code,p.report_period,p.kind,p.term,p.part)=
                (o.id,o.stock_code,o.report_period,o.kind,o.term,o.part)
                AND o.signal_day BETWEEN p.lo AND p.hi)
        GROUP BY 1,2,3,4,5,6,7''')
    con.execute('''CREATE TEMP TABLE new_association_links AS
        WITH numbered AS (SELECT *,date_diff('day',DATE '1970-01-01',signal_day)-
            row_number() OVER(PARTITION BY id,stock_code,report_period,kind,term,part ORDER BY signal_day) island
            FROM new_association_days)
        SELECT id,stock_code,report_period,kind,term,part,min(signal_day) lo,max(signal_day) hi,
            count_if(eligible)::BIGINT weight,count_if(joint)::BIGINT joint_weight
        FROM numbered GROUP BY id,stock_code,report_period,kind,term,part,island''')


def missing_role_sql():
    """Expand missing factors against their actual new-clock component snapshot."""
    entries = []
    for factor, roles in SLOTS.items():
        for role in roles:
            term, offset = ROLES[role]
            amount = 'cash_net' if factor == 'cash_profit' and role == 'net0' else role
            needed = f'd.{amount} IS NULL'
            if role.startswith('parent'):
                needed += ' AND d.parent_final IS NULL'
            if role.startswith('net') and factor != 'cash_profit':
                needed += ' AND d.net_final IS NULL'
            if offset != 'cur' and role.startswith(('parent', 'net')):
                needed += ' AND month(d.report_period)<>12'
            if factor == 'revenue_yoy':
                needed += " AND d.kind='general_only'"
            period = PERIODS[offset].replace('report_period', 'd.report_period')
            entries.append(f"('{factor}','{role}','{term}',{period},({needed}))")
    return ','.join(entries)


def reconstruct_month(con, *, exclude_alias=True):
    """Requires delta and gaps views, returning one actual day/factor/role need.

    Formula exclusions stay excluded. A scope-only failure with known amounts does
    not create a fictitious amount need. The audited alias issuer is a separate task.
    """
    exclude = "AND d.security_id<>'SZSE:300114'" if exclude_alias else ''
    con.execute(f"""CREATE OR REPLACE TEMP TABLE new_needs AS
        SELECT d.ord,d.security_id,d.stock_code,d.kind,d.report_period,d.first_disclosure,
            d.signal_day,d.trade_date,g.price_volume_valid,x.factor,x.role,x.term,x.part::DATE part,g.mask
        FROM delta d JOIN gaps g ON (d.ord,d.security_id,d.stock_code,d.trade_date)=
            (g.ord,g.security_id,g.stock_code,g.trade_date)
        CROSS JOIN LATERAL(VALUES {missing_role_sql()}) x(factor,role,term,part,needed)
        WHERE d.new_clock IS NOT NULL AND g.factor=x.factor AND x.needed
          AND g.disposition NOT IN ('recovered','formula_undefined','scope_incomparable','not_public')
          AND d.first_disclosure<d.signal_day AND d.signal_day-d.report_period BETWEEN 0 AND 250
          {exclude}""")


def aggregate_work(con):
    """Create the contract consumed by the unchanged target_rows directory join."""
    con.execute("""CREATE TEMP TABLE work AS
        SELECT stock_code,security_id,report_period,kind,term,part,min(signal_day) lo,max(signal_day) hi,
            count(DISTINCT (security_id,trade_date)) FILTER(WHERE price_volume_valid) weight,
            count(DISTINCT (security_id,trade_date)) FILTER(WHERE price_volume_valid AND bit_count(mask)=1) joint_weight
        FROM needs GROUP BY 1,2,3,4,5,6""")


def missing_clock_component_carriers(settings, pins, prior_links, output_directory):
    """Locate unqueued documents after new clocks, with immutable local audit output.

    Existing document IDs need no new acquisition: filing extraction reads every
    supported printed term, not only the original links. New associations to them
    are counted separately; they cannot be called new documents or recoveries.
    """
    folder = Path(output_directory)
    folder.mkdir(parents=True, exist_ok=True)
    reader = PublicationReader(settings)
    panel = reader.json(pins['local_panel'])
    if panel['dependencies']['baseline'] != pins['baseline'] or panel['dependencies']['evidence'] != pins['local']:
        raise ValueError('New-clock review requires the pinned local panel')
    months = []
    with duckdb.connect(config={'threads': 2, 'memory_limit': '1GB',
                                'temp_directory': str(folder / 'duckdb-temp')}) as con:
        for month, ref in sorted(panel['months'].items()):
            outputs = reader.json(ref)['outputs']
            bind_ref(con, reader, 'delta', outputs['amount_delta'])
            bind_ref(con, reader, 'gaps', outputs['gap_decisions'])
            count = con.execute('SELECT count(*) FROM delta WHERE new_clock IS NOT NULL').fetchall()[0][0]
            reconstruct_month(con)
            if not months:
                con.execute('CREATE TEMP TABLE needs AS FROM new_needs')
            else:
                con.execute('INSERT INTO needs FROM new_needs')
            months.append(dict(month=month, new_clocks=count))
        aggregate_work(con)
        core = reader.json(reader.json(read(V5)['evidence'])['dependencies']['financial'])
        bind(con, 'panda', [reader.file(p['file']) for p in core['partitions']])
        con.execute('''CREATE TEMP TABLE batch AS SELECT DISTINCT p.stock_code,p.report_end::DATE part,p.announced_on::DATE pub
            FROM panda p WHERE EXISTS(SELECT 1 FROM work w WHERE w.stock_code=p.stock_code
                AND p.announced_on::DATE<w.hi AND p.report_end::DATE=w.part)''')
        items = catalog(settings, con, reader, pins, False)
        ranking = target_rows(con)
        con.read_parquet(str(reader.file(prior_links))).create_view('prior_links')
        con.execute('''CREATE TEMP TABLE opportunities AS SELECT DISTINCT l.id,n.*
            FROM links l JOIN needs n ON (l.stock_code,l.report_period,l.kind,l.term,l.part)=
                (n.stock_code,n.report_period,n.kind,n.term,n.part)
            JOIN documents d ON d.id=l.id WHERE d.pub<n.signal_day''')
        # Compare real day coverage, not only a document ID or min/max interval.
        new_associations = con.execute('''SELECT count(*) FROM opportunities o WHERE NOT EXISTS(
            SELECT 1 FROM prior_links p WHERE (p.id,p.stock_code,p.report_period,p.kind,p.term,p.part)=
                (o.id,o.stock_code,o.report_period,o.kind,o.term,o.part) AND o.signal_day BETWEEN p.lo AND p.hi)''').fetchall()[0][0]
        association_segments(con)
        # Reconcile expansion of every segment exactly to its actual-day set.
        difference = con.execute('''WITH expanded AS (
            SELECT id,stock_code,report_period,kind,term,part,day::DATE signal_day
            FROM new_association_links,generate_series(lo,hi,INTERVAL '1 day') g(day)),
            actual AS (SELECT id,stock_code,report_period,kind,term,part,signal_day FROM new_association_days)
            SELECT count(*) FROM ((FROM expanded EXCEPT FROM actual) UNION ALL
                                 (FROM actual EXCEPT FROM expanded))''').fetchall()[0][0]
        if difference:
            raise ValueError('New-clock association segments contain date holes')
        with tempfile.TemporaryDirectory(dir=folder) as temporary:
            path = Path(temporary) / 'links.parquet'
            con.execute('COPY (FROM new_association_links ORDER BY ALL) TO ? (FORMAT PARQUET)', [str(path)])
            association_ref = _artifact(folder, 'association-links', 'parquet', path.read_bytes())
        association_statistics = dict(field_days=new_associations,
            association_days=con.execute('SELECT count(*) FROM new_association_days').fetchall()[0][0],
            segments=con.execute('SELECT count(*) FROM new_association_links').fetchall()[0][0],
            weight=con.execute('SELECT coalesce(sum(weight),0) FROM new_association_links').fetchall()[0][0],
            joint_weight=con.execute('SELECT coalesce(sum(joint_weight),0) FROM new_association_links').fetchall()[0][0],
            expanded_day_difference=difference)
        known = {row[0] for row in con.execute('SELECT DISTINCT id FROM prior_links').fetchall()}
        targets = []
        for did, *_ in ranking:
            if did in known:
                continue
            item = items[did]
            fields = []
            for main, term, part, lo, hi, days, eligible in con.execute('''SELECT report_period,term,part,
                min(signal_day),max(signal_day),count(DISTINCT (security_id,trade_date)),
                count(DISTINCT (security_id,trade_date)) FILTER(WHERE price_volume_valid)
                FROM opportunities WHERE id=? GROUP BY 1,2,3 ORDER BY 1,2,3''', [did]).fetchall():
                fields.append(dict(report_period=str(main), term=term, part=str(part), lo=str(lo), hi=str(hi),
                                   days=days, eligible=eligible))
            if fields:
                targets.append(dict(security_id=item['symbol'], part=str(quarter_end(item.get('quarter'))) if item.get('quarter') else None,
                                    pub=item['announced_on'], doc_id=did, documents=[item], fields=fields))
        missing = [t['doc_id'] for t in targets]
        cache = settings.raw / 'official_filings/ml_complete_v9/pdf_by_url'
        inventory = []
        for did, *_ in ranking:
            item = items[did]
            path = cache / did[:2] / (did + '.json')
            receipt_present = path.is_file()
            if receipt_present and read(path)['url'] != item['url']:
                raise ValueError('New-clock candidate cache URL mismatch')
            inventory.append(dict(doc_id=did, symbol=item['symbol'], pub=item['announced_on'],
                                  url=item['url'], prior_queue=did in known,
                                  cache_reference_present=bool(item.get('document')) or receipt_present))
        cached = []
        for target in targets:
            item = target['documents'][0]
            reference = item.get('document')
            path = cache / target['doc_id'][:2] / (target['doc_id'] + '.json')
            if path.is_file():
                receipt = read(path)
                if receipt['url'] != item['url']:
                    raise ValueError('New-clock source cache URL mismatch')
                reference = receipt['document']
            if reference:
                reader.file(reference)
                cached.append(target['doc_id'])
        opportunities = con.execute('''SELECT count(DISTINCT(security_id,trade_date)),
            count(DISTINCT(security_id,trade_date)) FILTER(WHERE price_volume_valid)
            FROM opportunities WHERE id IN(SELECT unnest(?::VARCHAR[]))''', [missing]).fetchall()[0]
        stats = dict(new_clock_days=sum(m['new_clocks'] for m in months),
                     missing_roles=con.execute('SELECT count(*) FROM needs').fetchall()[0][0],
                     candidate_documents=len(ranking), prior_documents=len(known),
                     candidate_cache_references=sum(d['cache_reference_present'] for d in inventory),
                     new_association_field_days=new_associations,
                     additional_documents=len(targets), cached=len(cached), missing=len(targets)-len(cached),
                     security_day_upper_bound=opportunities[0], eligible_upper_bound=opportunities[1],
                     missing_role_days=con.execute('''SELECT count(DISTINCT(security_id,trade_date)),
                         count(DISTINCT(security_id,trade_date)) FILTER(WHERE price_volume_valid) FROM needs''').fetchall()[0])
        stats['by_template'] = con.execute('''SELECT kind,count(DISTINCT id),
            count(DISTINCT(security_id,trade_date)),
            count(DISTINCT(security_id,trade_date)) FILTER(WHERE price_volume_valid)
            FROM opportunities GROUP BY kind ORDER BY kind''').fetchall()
    bundle = dict(version='ml_complete_v9_new_clock_component_review', local_panel=pins['local_panel'],
                  directory=pins['directory'], prior_links=prior_links, alias_excluded='SZSE:300114',
                  targets=targets, requests=[], statistics=stats, months=months, document_inventory=inventory,
                  association_links=association_ref, association_statistics=association_statistics,
                  cache_boundary='Candidate cache inventory checks references, not PDF hashes; additional document references are hash verified.',
                  boundary='Location opportunities only; no amounts accepted or recoveries asserted.')
    return _artifact(folder, 'targets', 'json', (json.dumps(bundle, ensure_ascii=False, sort_keys=True,
                                                         indent=2) + '\n').encode('utf-8'))
