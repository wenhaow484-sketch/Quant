"""Plan-bound prehistory for the first observed return windows."""
import json

from .config import PROJECT_ROOT
from .history_plan import validate_core_evidence
from .locking import exclusive_file_lock
from .market_cache import combined_calendar
from .post_open_core import read_open_core
from .published_experiments import PublicationReader


KIND = 'early_history_warmup_v1'
PERIOD = '2011-12'
TARGETS = ('2012-01', '2012-02')
EDGE = PERIOD+':'+TARGETS[0]


def warmup_path(settings):
    return settings.reports/KIND/'current.json'


def warmup_seam_path(settings):
    return settings.reports/KIND/'seam.json'


def warmup_record(reader, plan, reference):
    record = reader.json(reference)
    month = record['month']
    if (record['kind']!=KIND or record['plan']!=plan or record['period']!=PERIOD
            or record['research_ready'] is not False or month['base_core']['period']!=PERIOD
            or month['coverage_complete'] is not True or month['security_days']<=0):
        raise ValueError('early_warmup_plan_or_month_mismatch')
    return record


def current_warmup(reader, plan):
    path = warmup_path(reader.settings)
    if not path.is_file():
        return None, None
    ref = json.loads(path.read_bytes())
    return ref, warmup_record(reader,plan,ref)


def context_open_months(reader, plan, monthly, warmup):
    if not warmup:
        return monthly
    if PERIOD in monthly:
        raise ValueError('warmup_month_is_in_the_primary_plan')
    return monthly | {PERIOD:warmup_record(reader,plan,warmup)['month']}


def warmup_seam(reader, plan, reference):
    path = warmup_seam_path(reader.settings)
    if not reference or not path.is_file():
        return None, None
    ref = json.loads(path.read_bytes())
    record = reader.json(ref)
    if (record.get('left'),record.get('right'),record.get('plan'),record.get('warmup'))!=(PERIOD,TARGETS[0],plan,reference):
        raise ValueError('early_warmup_seam_version_mismatch')
    return ref, record


def register_warmup(settings, base_core, price_plan, open_selection, *, baseline=None):
    """Attach one fully verified context month and retain the pre-warmup comparison version."""
    from .market_factor_store import KIND as MARKET_KIND, current_market, update_pointer, write_object

    reader = PublicationReader(settings)
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    plan = pins['plan']
    active = reader.json(plan)
    prices = reader.json(price_plan)
    if active['start']!=TARGETS[0] or prices['period']!=PERIOD or base_core['period']!=PERIOD:
        raise ValueError('unexpected_early_warmup_month')
    quality = validate_core_evidence(settings,base_core)
    tables, opened, _ = read_open_core(settings,open_selection)
    calendar = combined_calendar(settings,[prices['calendar_reference']],[PERIOD])
    days = calendar[calendar.strftime('%Y-%m')==PERIOD]
    if (opened['base_core']!=base_core or not opened['coverage_complete']
            or not opened['expected_security_days'] or not tables['post_open'].open_post_verified.all()
            or opened['verified_open_rows']!=opened['expected_security_days']
            or opened['expected_security_days']!=len(tables['universe'])
            or prices['fingerprint']!=quality['plan_fingerprint']
            or prices['unit_contract']!=quality['unit_contract']
            or set(tables['universe'].trade_date)!=set(days)
            or prices['calendar']!=days.strftime('%Y%m%d').tolist()):
        raise ValueError('unaccepted_early_warmup_source')
    month = dict(base_core=base_core,price_plan=price_plan,open_selection=open_selection,
                 coverage_complete=True,security_days=opened['expected_security_days'])
    path = warmup_path(settings)
    with exclusive_file_lock(path.with_suffix('.lock'),timeout=30):
        existing_ref, existing = current_warmup(reader,plan)
        if existing_ref:
            if existing['month']!=month or (baseline and existing['baseline']!=baseline):
                raise ValueError('early_warmup_registration_conflict')
            return existing_ref
        before, original = (baseline,reader.json(baseline)) if baseline else current_market(settings)
        if (not before or original['kind']!=MARKET_KIND or original['sources']['early_plan']!=plan
                or original['sources'].get('warmup') or not all(p in original['months'] for p in TARGETS)):
            raise ValueError('pre_warmup_market_baseline_required')
        record = dict(kind=KIND,plan=plan,period=PERIOD,month=month,baseline=before,research_ready=False)
        ref = write_object(settings,path.parent/'releases',record)
        update_pointer(path,ref)
        return ref
