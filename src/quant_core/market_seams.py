"""Publish independent two-month open/close evidence as each historical edge passes."""
import json
import re

import pandas as pd

from .config import PROJECT_ROOT
from .early_warmup import EDGE as WARMUP_EDGE, context_open_months, warmup_seam, warmup_seam_path
from .early_window import verified_edge
from .locking import exclusive_file_lock
from .market_cache import combined_calendar
from .market_factor_sources import certified_seam, seam_index_path
from .market_factor_store import current_market
from .infra.publication import update_pointer, write_object
from .infra.artifacts import file_reference, immutable_report
from .post_open_core import BRIDGE_POLICY, open_bridge
from .infra.publication import PublicationReader


KIND = 'market_seams_v1'


def read_index(reader, plan, *, warmup=None):
    path = seam_index_path(reader.settings)
    if path.is_file():
        index = reader.json(json.loads(path.read_bytes()))
        if index['kind'] != KIND or index['plan'] != plan or WARMUP_EDGE in index['seams']:
            raise ValueError('market_seam_plan_mismatch')
    else:
        index = dict(kind=KIND, plan=plan, seams={})
    ref, _ = warmup_seam(reader,plan,warmup)
    if ref:
        index = index | {'seams':index['seams'] | {WARMUP_EDGE:ref}}
    return index


def market_batch(settings, sha=None, *, include_february_seed=False):
    reader = PublicationReader(settings)
    if sha is None:
        ref, market = current_market(settings)
        if not ref:
            raise ValueError('market_factor_baseline_missing')
    else:
        if not re.fullmatch('[0-9a-f]{64}', sha):
            raise ValueError('invalid_market_version')
        ref = dict(path='reports/market_factor_history_v1/releases/'+sha+'.json', sha256=sha)
        market = reader.json(ref)
    if market['kind'] != 'market_factor_history_v1':
        raise ValueError('invalid_market_release')
    sources = market['sources']
    opened = reader.json(sources['open'])
    if opened['plan'] != reader.json(sources['early_plan'])['fingerprint']:
        raise ValueError('market_and_open_sources_disagree')
    # The explicit warmup may support the first target without joining the history plan.
    last = '2021-02' if include_february_seed else '2021-01'
    months = {month: info for month, info in opened['monthly'].items() if month <= last and month in market['months']}
    parts = market['months'] | market.get('context_months',{})
    months = context_open_months(reader,sources['early_plan'],months,sources.get('warmup'))
    for month, info in months.items():
        if any(info[key] != parts[month]['source'][key] for key in ('base_core','price_plan','open_selection')):
            raise ValueError('market_and_seam_core_disagree_'+month)
    return reader, ref, market, months


def following(left):
    return str(pd.Period(left, freq='M') + 1)


def proof_coverage(reader, core, left, right, refs):
    expected = [core[month]['open_selection'] for month in (left, right)]
    seen = set()
    batches = {}
    keys = 0
    for ref in refs:
        proof = reader.json(ref)
        symbols = set(proof['symbols'])
        if (proof['kind'] != BRIDGE_POLICY or proof['periods'] != [left,right]
                or proof['core_references'] != expected or not proof['pass']
                or proof['expected_keys'] <= 0 or proof['verified_keys'] != proof['expected_keys']
                or not symbols or len(symbols) != len(proof['symbols'])):
            raise ValueError('market_seam_inconsistent_proof')
        raw = proof['probe_reference']['record']
        batch = raw['batch_id']
        identity = (raw['manifest_sha256'],symbols,proof['verified_keys'])
        if batch in batches and batches[batch] == identity:
            # The same independent quote can be certified in multiple published
            # windows with different calendar hashes. Count its business keys once.
            continue
        if batch in batches or seen & symbols:
            raise ValueError('market_seam_overlapping_proof')
        batches[batch] = identity
        seen.update(symbols)
        keys += proof['verified_keys']
    return keys == sum(core[m]['security_days'] for m in (left,right))


def install(reader, plan, core, ref, *, warmup=None):
    edge = reader.json(ref)
    left,right = edge['left'],edge['right']
    audit = certified_seam(reader,ref,plan,left,right,core)
    if edge.get('failed_open_proofs') or audit['keys'] != sum(core[m]['security_days'] for m in (left,right)):
        raise ValueError('market_seam_evidence_incomplete')
    key = left+':'+right
    if key == WARMUP_EDGE:
        if not warmup or edge.get('warmup')!=warmup:
            raise ValueError('market_warmup_seam_source_missing')
        path = warmup_seam_path(reader.settings)
        with exclusive_file_lock(path.with_suffix('.lock'),timeout=30):
            saved, _ = warmup_seam(reader,plan,warmup)
            if saved and saved!=ref:
                raise ValueError('market_seam_publication_conflict')
            if not saved:
                update_pointer(path,ref)
            return ref
    folder = reader.settings.reports / KIND
    with exclusive_file_lock(folder/'index.lock',timeout=30):
        index = read_index(reader,plan)
        if key in index['seams']:
            current = reader.json(index['seams'][key])
            if (current['source_versions'] != edge['source_versions'] or
                    {p['sha256'] for p in current['open_proofs']} != {p['sha256'] for p in edge['open_proofs']}):
                raise ValueError('market_seam_publication_conflict')
            return index['seams'][key]
        index['seams'][key] = ref
        version = write_object(reader.settings,folder/'releases',index)
        update_pointer(seam_index_path(reader.settings),version)
        return ref


def existing_evidence(reader, market, core, left, right):
    """Recover the original independent close batch alongside older verified open windows."""
    settings, sources = reader.settings, market['sources']
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    if pins['plan'] != sources['early_plan']:
        raise ValueError('market_and_historical_plan_disagree')
    for ref in pins.get('seams', []):
        edge = reader.json(ref)
        if (edge['left'],edge['right']) == (left,right):
            return install(reader,sources['early_plan'],core,ref)
    for window_ref in sources['windows'].values():
        window = reader.json(window_ref)
        months = window['months']
        for pair, close_ref in zip(zip(months,months[1:]),window['close_bridges'],strict=True):
            if pair != (left,right):
                continue
            close = reader.json(close_ref)
            proofs = [ref for ref in window['open_proofs'] if reader.json(ref)['periods'] == [left,right]]
            bridge = file_reference(settings,immutable_report(settings,'early_window_bridge_plan',close['plan']))
            edge = dict(left=left,right=right,plan=window['plan'],opened=window['opened'],
                        source_versions=close['plan']['source_versions'],bridge_plan=bridge,
                        close_bridge=close_ref,open_proofs=proofs,reused_window=window_ref,
                        passed=True,stopped_reason=None,research_ready=False)
            return install(reader,sources['early_plan'],core,
                           file_reference(settings,immutable_report(settings,'early_history_seam',edge)))
    # A later full-label release may have its own certified edge without an early
    # sample-window receipt. Reuse its independent probes in the pair verifier.
    return None


def rebind_probes(reader, previous, core, left, right, days):
    rebound, cache = [], {}
    for ref in previous:
        old = reader.json(ref)
        inputs = [core[m]['open_selection'] for m in (left,right)]
        proof = open_bridge(reader.settings,inputs,old['probe_reference'],days,core_cache=cache)
        if proof != old | {'calendar_hash':proof['calendar_hash']}:
            raise ValueError('historical_probe_recheck_differs')
        bound = file_reference(reader.settings,immutable_report(reader.settings,'early_open_bridge',proof))
        if bound not in rebound:
            rebound.append(bound)
    return rebound


def check_edge(reader, market, core, left, right):
    settings,sources = reader.settings,market['sources']
    previous = market['months'][right]['proofs']
    context = left+':'+right==WARMUP_EDGE
    if not context and proof_coverage(reader,core,left,right,previous):
        recovered = existing_evidence(reader,market,core,left,right)
        if recovered:
            return dict(state='market_verified',seam=recovered)
    calendars = [reader.json(core[p]['price_plan'])['calendar_reference'] for p in (left,right)]
    days = combined_calendar(settings,calendars,[left,right])
    prior = rebind_probes(reader,previous,core,left,right,days)
    edge = verified_edge(settings,reader,core,left,right,calendars,days,{},prior=prior,cached_only=left=='2021-01')
    edge.update(plan=sources['early_plan'],opened=sources['open'],research_ready=False)
    if context:
        edge['warmup'] = sources['warmup']
    ref = file_reference(settings,immutable_report(settings,'early_history_seam',edge))
    if not edge['passed']:
        return dict(state='blocked',reason=edge['stopped_reason'] or 'price_conflict',evidence=ref)
    return dict(state='published',seam=install(reader,sources['early_plan'],core,ref,warmup=sources.get('warmup')))


def collect(settings, baseline=None, left=None):
    reader,market_ref,market,core = market_batch(settings,baseline,include_february_seed=left=='2021-01')
    sources = market['sources']
    edges = [m for m in sorted(core) if following(m) in core]
    if left is not None:
        if left not in edges:
            raise ValueError('two_adjacent_accepted_months_required')
        edges = [left]
    outcomes = {}
    for month in edges:
        right = following(month)
        key = month+':'+right
        folder = settings.reports/KIND
        # Different edges use independent resumable task ledgers. Hold one edge
        # lock through validation and installation to serialize concurrent retries.
        with exclusive_file_lock(folder/'locks'/(month+'.lock'),timeout=180):
            index = read_index(reader,sources['early_plan'],warmup=sources.get('warmup'))
            saved = index['seams'].get(key)
            try:
                if saved:
                    certified_seam(reader,saved,sources['early_plan'],month,right,core)
                    outcomes[key] = dict(state='reused',seam=saved)
                elif not all(core[p]['coverage_complete'] and core[p]['open_selection'] for p in (month,right)):
                    outcomes[key] = dict(state='blocked',reason='open_core_incomplete')
                else:
                    outcomes[key] = check_edge(reader,market,core,month,right)
            except (ValueError, FileNotFoundError) as exc:
                failure = dict(kind='market_seam_evidence_failure',market=market_ref,
                               pair=key,reason=str(exc)[:300],research_ready=False)
                ref = file_reference(settings,immutable_report(settings,'market_seam_failure',failure))
                outcomes[key] = dict(state='blocked',reason='source_validation_failed',evidence=ref)
        print(key,outcomes[key]['state'],outcomes[key].get('reason',''),flush=True)
        if outcomes[key].get('reason') in ('client_daily_limit','client_cooldown','client_rate_limit','rate_limit','authentication','retry_window'):
            break
    result = dict(kind='market_seam_batch_v1',market=market_ref,requested=edges,outcomes=outcomes)
    return file_reference(settings,immutable_report(settings,'market_seam_batch',result))
