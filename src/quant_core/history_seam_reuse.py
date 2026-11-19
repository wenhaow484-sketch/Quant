"""Adopt completed independent price checks in the matching historical job graph."""
import json

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .early_history_live import load_live
from .history_runner import history_catalog, open_history
from .market_factor_sources import certified_seam, seam_index_path
from .published_experiments import PublicationReader


def checked_receipts(settings, plan):
    """Resolve immutable market proofs before opening the writable history catalog."""
    pointer = seam_index_path(settings)
    if not pointer.is_file():
        return {}
    reader = PublicationReader(settings)
    release = json.loads((PROJECT_ROOT / 'config/early_history_release_v1.json').read_bytes())
    index = reader.json(json.loads(pointer.read_bytes()))
    if (reader.json(release['plan']) != plan or index['kind'] != 'market_seams_v1'
            or index['plan'] != release['plan']):
        raise ValueError('接缝证据与历史任务计划不一致')
    months = load_live(reader, release)['open']['monthly']
    receipts = {}
    for pair, ref in index['seams'].items():
        left, right = pair.split(':')
        certified_seam(reader, ref, release['plan'], left, right, months)
        seam = reader.json(ref)
        bridge = reader.json(seam['bridge_plan'])
        if bridge['parent_price_plan_hash'] != reader.json(months[right]['price_plan'])['fingerprint']:
            raise ValueError('独立取数批次与当月价格计划不一致')
        receipts['bridge:' + pair] = {
            'periods': (left, right), 'cores': seam['source_versions'],
            'calendar_versions': {fingerprint(r) for r in bridge['calendar_references']},
            'price_plan': months[right]['price_plan'],
            'payload': dict(bridge_result=True, report_reference=seam['close_bridge'],
                            plan=seam['bridge_plan'], independent_seam=ref),
        }
    return receipts


def adopt_pending(store, receipts):
    jobs, selections, calendars = store.jobs(), store.selections(), store.calendars()
    adopted = []
    for job, proof in receipts.items():
        left, right = proof['periods']
        if job not in jobs or job != f'bridge:{left}:{right}':
            raise ValueError('接缝不属于当前任务图')
        # Keep previous attempts, pauses and explicit invalidations in their original state.
        if jobs[job] != dict(state='PENDING', payload={}, reason=None):
            continue
        if any(jobs['month:' + p]['state'] not in ('COMPLETED', 'REUSED') for p in (left, right)):
            continue
        if any(p[:4] not in calendars for p in (left, right)):
            continue
        if ([selections[p]['core_reference'] for p in (left, right)] != proof['cores']
                or selections[right]['price_plan'] != proof['price_plan']
                or {fingerprint(calendars[p[:4]]) for p in (left, right)} != proof['calendar_versions']):
            raise ValueError('接缝的 Core、价格计划或交易日历与任务账本不一致')
        store.set_job(job, 'REUSED', proof['payload'])
        store.event(dict(kind='verified_market_seam_reused', job=job, reference=proof['payload']['independent_seam']))
        adopted.append(job)
    return adopted


def reuse_market_seams(settings, plan, receipts=None):
    if not history_catalog(settings, plan).is_file():
        return []
    receipts = checked_receipts(settings, plan) if receipts is None else receipts
    if not receipts:
        return []
    with open_history(settings, plan) as store:
        store.con.execute('BEGIN TRANSACTION')
        try:
            adopted = adopt_pending(store, receipts)
        except BaseException:
            store.con.execute('ROLLBACK')
            raise
        store.con.execute('COMMIT')
        return adopted
