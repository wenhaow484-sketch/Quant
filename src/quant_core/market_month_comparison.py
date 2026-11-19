"""Keep the observed pre-seam partition for each newly arriving market month."""
import json

from .bulk_month import fingerprint
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer
from .market_seam_audit import KIND as AUDIT_KIND, audit


def _folder(reader, part):
    key = fingerprint(dict(source=part['source'],calendar=part['calendar']))
    return reader.settings.reports/'market_monthly_acceptance_v1'/'comparisons'/part['period']/key


def remember_before(reader, market_ref, month):
    part = reader.json(market_ref)['months'][month]
    if part['proofs']:
        raise ValueError('market_month_already_has_incoming_proofs')
    folder = _folder(reader,part)
    with exclusive_file_lock(folder/'baseline.lock',timeout=30):
        path = folder/'before.json'
        if not path.is_file():
            update_pointer(path,market_ref)
        return json.loads(path.read_bytes())


def load_comparison(reader, part):
    if not part['proofs']:
        return None
    folder = _folder(reader,part)
    path = folder/(part['data']['sha256']+'.json')
    if not path.is_file():
        return None
    ref = json.loads(path.read_bytes())
    record = reader.json(ref)
    before = json.loads((folder/'before.json').read_bytes())
    earlier = reader.json(before)['months'][part['period']]
    if (record['kind']!=AUDIT_KIND or record['period']!=part['period'] or not record['passed']
            or record['baseline']!=before or earlier['proofs'] or earlier['source']!=part['source']
            or earlier['calendar']!=part['calendar'] or earlier['data']!=record['original_data']
            or record['target_data']['sha256']!=part['data']['sha256']
            or record['sources'][part['period']]['core']!=part['source']['base_core']):
        raise ValueError('incremental_seam_comparison_version_mismatch')
    return ref,record


def compare_observed(reader, market_ref, part):
    folder = _folder(reader,part)
    path = folder/'before.json'
    if not part['proofs'] or not path.is_file() or load_comparison(reader,part):
        return None
    before = json.loads(path.read_bytes())
    ref = audit(reader.settings,before,market_ref,[part['period']])[part['period']]
    update_pointer(folder/(part['data']['sha256']+'.json'),ref)
    return load_comparison(reader,part)[0]
