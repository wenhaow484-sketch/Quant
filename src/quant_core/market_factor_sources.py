"""Resolve only the explicitly accepted Core months, calendars and adjusted-price proofs."""
import json

import duckdb
import pandas as pd

from .config import PROJECT_ROOT, within_root
from .early_history_live import load_live
from .identity_alias import ALIAS, EFFECTIVE, SECURITY_ID, TRANSITION_POLICY
from .identity_events import POLICY as INTERVAL_POLICY
from .lake import quote
from .market_cache import combined_calendar
from .post_open_core import BRIDGE_POLICY
from .return_identity import identity_tables, load_identity_evidence


def history_sources(reader):
    early = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    frozen = json.loads((PROJECT_ROOT/'config/research_reference_v1.json').read_bytes())['inputs']['acceptance']
    live = load_live(reader, early)
    accepted = reader.json(frozen)
    if not accepted['pass']:
        raise ValueError('frozen_market_history_not_accepted')
    months = {}
    for source in (accepted['monthly'], live['open']['monthly']):
        for period, item in source.items():
            spec = {k: item[k] for k in ('base_core','price_plan','open_selection')}
            if period in months and months[period] != spec:
                raise ValueError('overlapping_market_versions_disagree')
            months[period] = spec
    edges = {k: v['open_evidence'] for k,v in accepted['completed_open_close_boundaries'].items()}
    def add(proofs):
        for ref in proofs:
            pair = ':'.join(reader.json(ref)['periods'])
            if ref not in edges.setdefault(pair, []):
                edges[pair].append(ref)
    for ref in early.get('seams', []):
        seam = reader.json(ref)
        if seam['plan']==early['plan'] and seam['passed']:
            add(seam['open_proofs'])
    for window in live['windows'].values():
        add(window['open_proofs'])
    if live['labels']:
        for item in live['labels']['months'].values():
            if item['state']=='COMPLETED':
                add(item['bridges'])
    transition = reader.json(months[EFFECTIVE[:7]]['base_core']['quality'])['source']['identity_resolution']
    if reader.json(transition)['kind'] != TRANSITION_POLICY:
        raise ValueError('missing_verified_identity_transition')
    return months, edges, transition, dict(frozen=frozen, early_plan=early['plan'], **live['refs'])


def proven_symbols(reader, proofs, left, right, sources):
    codes = set()
    for ref in proofs:
        report = reader.json(ref)
        if (report['kind'] != BRIDGE_POLICY or report['periods'] != [left,right] or
                report['core_references'] != [sources[m]['open_selection'] for m in (left,right)] or
                not report['pass'] or report['verified_keys'] <= 0 or report['verified_keys'] != report['expected_keys']):
            raise ValueError('invalid_market_adjustment_proof')
        codes.update(report['symbols'])
    return codes


def calendar_for(reader, period, source):
    plan = reader.json(source['price_plan'])
    days = combined_calendar(reader.settings,[plan['calendar_reference']],[period])
    target = days[days.strftime('%Y-%m')==period]
    if (plan['period']!=period or list(target.strftime('%Y%m%d')) != plan['calendar'] or
            not len(target) or not target.is_unique):
        raise ValueError('market_month_calendar_mismatch')
    after = days[days>target[-1]]
    return list(target.strftime('%Y-%m-%d')), after[0].date().isoformat() if len(after) else None


def selected_views(reader, con, selected, names):
    root = within_root(reader.settings.warehouse, selected['root'])
    manifest = reader.json(selected['manifest'])
    if not root.is_relative_to(reader.settings.core) or manifest['research_ready'] is not False:
        raise ValueError('invalid_market_core_root_or_scope')
    for name in names:
        files = []
        for part in manifest['files']:
            if part['table']==name:
                path = within_root(root, part['path'])
                relative = path.relative_to(reader.settings.warehouse).as_posix()
                files.append(quote(reader.file(dict(path=relative,sha256=part['sha256']))))
        if not files:
            raise ValueError('missing_market_core_table_'+name)
        con.execute('create temp view '+name+' as select * from read_parquet(['+','.join(files)+'],hive_partitioning=false)')


def read_market_month(reader, period, source, transition):
    base = source['base_core']
    quality = reader.json(base['quality'])
    if (base['period']!=period or quality['period']!=period or not quality['structural_pass'] or
            not quality['execution_complete'] or quality['confirmed_pool_omitted_security_days'] or quality['research_ready']):
        raise ValueError('unaccepted_market_core')
    with duckdb.connect(config={'threads':2}) as con:
        selected_views(reader,con,base,('universe','daily_prices','adjusted_close','status_daily'))
        opened = source['open_selection']
        if opened:
            selection = reader.json(opened)
            report = reader.json(selection['quality'])
            if (selection['base_core']!=base or report['base_core']!=base or
                    not report['financial_pass'] or not report['structural_pass']):
                raise ValueError('market_open_core_mismatch')
            selected_views(reader,con,selection,('post_open',))
        else:
            con.execute('create temp view post_open as select stock_code,trade_date,NULL::double open_post,false open_post_verified from universe where false')
        cols = {row[0] for row in con.execute('describe universe').fetchall()}
        extras = ''.join(',u.'+c for c in ('security_id','identity_resolution_id') if c in cols)
        frame = con.execute(f'''select u.stock_code,u.trade_date,coalesce(u.identity_warning,true) identity_warning{extras},
            coalesce(u.entry_candidate and s.is_st=false and s.is_suspended=false and not u.identity_warning,false) entry_candidate,
            s.is_st,s.is_suspended,cast(p.trade_status_native as varchar) trade_status_native,p.units_verified,
            p.open,p.high,p.low,p.close,p.volume_shares,p.amount_cny,a.close_post,
            case when o.open_post_verified then o.open_post end open_post
            from universe u left join daily_prices p using(stock_code,trade_date)
            left join adjusted_close a using(stock_code,trade_date) left join status_daily s using(stock_code,trade_date)
            left join post_open o using(stock_code,trade_date) order by u.stock_code,u.trade_date''').fetchdf()
    frame['trade_date'] = pd.to_datetime(frame.trade_date).dt.normalize()
    if (len(frame)!=quality['expected_security_days'] or frame.duplicated(['stock_code','trade_date']).any()
            or set(frame.trade_date.dt.strftime('%Y-%m'))!={period}):
        raise ValueError('market_input_grain_changed')
    # Use the accepted Core identity and bound event. The original code remains on every row.
    ref = quality['source'].get('identity_resolution')
    if ref and reader.json(ref)['kind']==INTERVAL_POLICY:
        evidence = load_identity_evidence(reader.settings,[ref])
        frame['security_id'] = identity_tables({'universe':frame},evidence)['universe']['_return_id']
    else:
        ids = frame.get('security_id',frame.stock_code).fillna(frame.stock_code)
        claimed = ids.ne(frame.stock_code)
        if claimed.any() and (not ref or not frame.loc[claimed,'identity_resolution_id'].eq(ref['sha256']).all()):
            raise ValueError('unverified_market_security_identity')
        frame['security_id'] = ids
    if period>=EFFECTIVE[:7]:
        event = reader.json(transition)
        if event['effective_date']!=EFFECTIVE or event['security_id']!=SECURITY_ID:
            raise ValueError('invalid_market_identity_transition')
        after = frame.stock_code.eq(ALIAS)&frame.trade_date.ge(pd.Timestamp(EFFECTIVE))&~frame.identity_warning
        frame.loc[after,'security_id'] = SECURITY_ID
    if frame.duplicated(['security_id','trade_date']).any():
        raise ValueError('duplicate_market_security_day')
    return frame.drop(columns=['identity_resolution_id'],errors='ignore')
