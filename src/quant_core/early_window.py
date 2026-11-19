"""Build a complete early open-to-open window as soon as its adjacent Core months exist."""
import json

import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .cross_storage import build_selected_mart,publish_cross_month
from .early_open import feature_reference
from .early_warmup import PERIOD as WARMUP_PERIOD, TARGETS as WARMUP_TARGETS, context_open_months, current_warmup
from .history_bridge import UnionBridgeSession,make_union_bridge
from .market_cache import combined_calendar
from .market_month import file_reference,immutable_report
from .open_returns import window_requirements
from .open_returns_storage import build_open_mart,publish_open_mart
from .post_open_core import open_bridge
from .published_experiments import PublicationReader


def verified_edge(settings,reader,core,left,right,calendar_refs,days,cache,prior=(),*,cached_only=False):
    parent = reader.json(core[right]['price_plan'])
    versions = [core[m]['base_core'] for m in (left,right)]
    inputs = [core[m]['open_selection'] for m in (left,right)]
    bridge = make_union_bridge(settings,parent,versions,calendar_refs,post_open=True,prior_results=prior)
    if cached_only and bridge['tasks']:
        raise ValueError('seed_boundary_independent_quotes_incomplete')
    plan_ref = file_reference(settings,immutable_report(settings,'early_window_bridge_plan',bridge))
    result = UnionBridgeSession(settings,parent,bridge).run(independent_ledger=
          'early_window_bridges/'+bridge['fingerprint']+'.duckdb')
    proofs,failures = [],[]
    if result['pass']:
        for probe in result['raw_references']:
            try:
                verified = open_bridge(settings,inputs,probe,days,core_cache=cache)
            except ValueError as exc:
                failures.append(dict(probe=probe,reason=str(exc)))
                continue
            proofs.append(file_reference(settings,immutable_report(settings,'early_open_bridge',verified)))
    return dict(left=left,right=right,source_versions=versions,bridge_plan=plan_ref,
                close_bridge=result['report_reference'],open_proofs=proofs,failed_open_proofs=failures,
                passed=bool(result['pass'] and proofs and not failures),
                stopped_reason='open_bridge_failed' if failures else result['stopped_reason'])


def publish_seam(settings,left):
    from .early_history_live import load_live
    reader = PublicationReader(settings)
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    live = load_live(reader,pins)
    warmup = current_warmup(reader,pins['plan'])[0] if left==WARMUP_PERIOD else None
    core = context_open_months(reader,pins['plan'],live['open']['monthly'],warmup)
    right = str(pd.Period(left,'M')+1)
    if any(not core.get(m,{}).get('coverage_complete') for m in (left,right)):
        raise ValueError('verified_seam_Core_missing')
    calendars = [reader.json(core[m]['price_plan'])['calendar_reference'] for m in (left,right)]
    days = combined_calendar(settings,calendars,[left,right])
    edge = verified_edge(settings,reader,core,left,right,calendars,days,{})
    if left==WARMUP_PERIOD:
        edge['warmup'] = warmup
    return file_reference(settings,immutable_report(settings,'early_history_seam',edge|dict(
        plan=pins['plan'],opened=live['refs']['open'],research_ready=False)))


def publish_window(settings,period,*,verified_seams=None):
    from .early_history_live import load_live
    reader = PublicationReader(settings)
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    live = load_live(reader,pins)
    opened = live['open']
    opened_ref = live['refs']['open']
    plan = reader.json(pins['plan'])
    if opened['plan'] != plan['fingerprint'] or period not in opened['monthly'] or period >= '2021-01':
        raise ValueError('window_outside_pinned_early_Core')
    warmup = current_warmup(reader,pins['plan'])[0] if period in WARMUP_TARGETS else None
    core = context_open_months(reader,pins['plan'],opened['monthly'],warmup)
    target = pd.Period(period,'M')
    neighborhood = [str(target+i) for i in range(-2,3) if str(target+i) in core]
    calendars = {}
    for month in neighborhood:
        ref = reader.json(core[month]['price_plan'])['calendar_reference']
        calendars[fingerprint(ref)] = ref
    days = combined_calendar(settings,list(calendars.values()),[min(neighborhood),max(neighborhood)])
    window = window_requirements(days,period)
    required = window['required_months']
    if not window['calendar_complete'] or not all(core.get(m,{}).get('coverage_complete') for m in required):
        raise ValueError('calendar_or_verified_adjacent_open_Core_missing')
    base = [core[m]['base_core'] for m in required]
    opens = [core[m]['open_selection'] for m in required]
    saved = live['windows'].get(period)
    if saved and saved['months']==required:
        historical = context_open_months(reader,pins['plan'],reader.json(saved['opened'])['monthly'],saved.get('warmup'))
        if all(historical[m]['open_selection']==core[m]['open_selection'] for m in required):
            return live['refs']['windows'][period]
    prior = {}
    if verified_seams is None:
        for sample in live['windows'].values():
            for pair,ref in zip(zip(sample['months'],sample['months'][1:]),sample['close_bridges'],strict=True):
                prior.setdefault(pair,[]).append(ref)
        for ref in pins.get('seams',[]):
            seam = reader.json(ref)
            if seam['passed'] and seam['plan']==pins['plan']:
                prior.setdefault((seam['left'],seam['right']),[]).append(seam['close_bridge'])
    close_bridges,open_proofs = [],[]
    cache = {}
    for left,right in zip(required,required[1:]):
        if verified_seams is None:
            edge = verified_edge(settings,reader,core,left,right,list(calendars.values()),days,cache,prior.get((left,right),()))
            if not edge['passed']:
                ref = file_reference(settings,immutable_report(settings,'early_window_blocked',edge))
                raise ValueError('independent_early_window_bridge_failed: '+ref['path'])
        else:
            from .market_factor_sources import certified_seam
            from .market_seams import rebind_probes
            seam = verified_seams.get(left+':'+right)
            if not seam:
                raise ValueError('verified_window_seam_missing_'+left+'_'+right)
            edge = certified_seam(reader,seam,pins['plan'],left,right,core)
            if any(reader.json(ref)['calendar_hash']!=fingerprint(days.strftime('%Y%m%d').tolist())
                   for ref in edge['open_proofs']):
                edge['open_proofs'] = rebind_probes(reader,edge['open_proofs'],core,left,right,days)
        close_bridges.append(edge['close_bridge'])
        open_proofs.extend(edge['open_proofs'])
        print('Verified boundary',left,right,flush=True)
    bundle = file_reference(settings,immutable_report(settings,'early_window_close_bridges',dict(
        kind='adjusted_bridge_bundle_v1',source_versions=base,results=close_bridges)))
    features,quality = build_selected_mart(settings,base,days,target_period=period,bridge_reference=bundle)
    feature = publish_cross_month(settings,features,quality,backup_before_update=True)
    selection = feature_reference(settings,period,dict(publication_id=feature['publication_id'],
                                  quality=file_reference(settings,feature['quality_report'])))
    labels,quality = build_open_mart(settings,core_references=opens,feature_selection=selection,
                                     calendar=days,bridge_references=open_proofs)
    validate_window_statistics(quality['horizon_statistics'],core[period]['security_days'])
    result = dict(
        kind='early_open_window_v1',plan=pins['plan'],opened=opened_ref,period=period,months=required,
        close_bridges=close_bridges,open_proofs=open_proofs,features=selection,
        labels=publish_open_mart(settings,labels,quality),rows=len(labels),statistics=quality['horizon_statistics'],
        research_ready=False)
    if WARMUP_PERIOD in required:
        result['warmup'] = warmup
    return file_reference(settings,immutable_report(settings,'early_window',result))


def validate_window_statistics(statistics, rows):
    if not rows or set(statistics)!={'5','10','20'}:
        raise ValueError('incomplete_early_label_horizons')
    for counts in statistics.values():
        reasons = counts['status_counts']
        if (counts['rows']!=rows or counts['valid']!=reasons.get('ok_post_open_price_return',0)
                or counts['missing']!=rows-counts['valid'] or sum(reasons.values())!=rows
                or any(v<0 for v in reasons.values()) or reasons.get('calendar_right_boundary',0)
                or reasons.get('missing_selected_month_context',0) or reasons.get('unverified_open_post_bridge',0)):
            raise ValueError('incomplete_early_label_evidence')
