"""Publish immutable early-history snapshots and a plan-bound atomic current pointer."""
import json
import os
import time
from tempfile import NamedTemporaryFile
from pathlib import Path

from .config import PROJECT_ROOT
from .early_history import checkpoint_months
from .early_open import certify_months
from .locking import exclusive_file_lock
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader


def live_path(settings,plan):
    return settings.reports/'early_history_live_v1'/plan['fingerprint']/'current.json'


def load_live(reader,frozen_release):
    plan = reader.json(frozen_release['plan'])
    path = live_path(reader.settings,plan)
    if path.exists():
        anchor = json.loads(path.read_bytes())
        publication = reader.json(anchor)
        if publication['plan']!=frozen_release['plan'] or publication['kind']!='early_history_live_v1':
            raise ValueError('early_live_plan_version_mismatch')
        refs = publication['refs']
    else:
        refs = dict(progress=None,open=frozen_release['open'],windows={},labels=None)
    refs = dict(refs,windows=dict(refs['windows']))
    opened = reader.json(refs['open'])
    refs['progress'] = refs['progress'] or opened['progress']
    progress = reader.json(refs['progress'])
    if opened['plan']!=plan['fingerprint'] or progress['plan_fingerprint']!=plan['fingerprint']:
        raise ValueError('early_month_sources_belong_to_different_plan')
    for period,month in opened['monthly'].items():
        if month['base_core'] != progress['months'][period]['core_reference']:
            raise ValueError('early_open_Core_mismatch')
    for ref in frozen_release.get('sample_windows',[]):
        sample = reader.json(ref)
        refs['windows'].setdefault(sample['period'],ref)
    windows = {period:reader.json(ref) for period,ref in refs['windows'].items()}
    for period,window in windows.items():
        if window['plan']!=frozen_release['plan'] or window['period']!=period:
            raise ValueError('early_window_plan_version_mismatch')
    labels = reader.json(refs['labels']) if refs['labels'] else None
    if labels and labels['plan']!=plan['fingerprint']:
        raise ValueError('early_label_plan_version_mismatch')
    return dict(progress=progress,open=opened,windows=windows,labels=labels,refs=refs)


def publish_live(settings,plan,*,progress=None,window=None,labels=None):
    index = _publish_history(settings,plan,progress=progress,window=window,labels=labels)
    # A published market-factor workspace is enrolled in incremental updates.
    # Leave the collector's locks and quota entirely with their original owner.
    if (settings.reports/'market_factor_history_v1'/'current.json').is_file():
        from .market_factor_follow import start_follow
        try:
            start_follow(settings)
        except (OSError, RuntimeError) as exc:
            print('Market factor follower launch delayed',type(exc).__name__,flush=True)
    # Finance consumes the chosen immutable checkpoint after the market writer
    # has released its lock. Its queue and failure receipts have a separate owner.
    from .early_financial_live import consume_available
    accepted = PublicationReader(settings).json(index)['refs']['progress']
    try:
        financial = consume_available(settings,accepted)
    except Exception as exc:
        failure = dict(kind='early_financial_dispatch_failure',market_release=index,progress=accepted,
                       exception=type(exc).__name__,research_ready=False)
        receipt = file_reference(settings,immutable_report(settings,'early_financial_dispatch_failure',failure))
        print('Financial evidence blocked',receipt,flush=True)
    else:
        print('Financial evidence',financial.get('state'),flush=True)
    return index


def _publish_history(settings,plan,*,progress=None,window=None,labels=None):
    release = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    reader = PublicationReader(settings)
    if reader.json(release['plan'])!=plan:
        raise ValueError('cannot_publish_other_history_plan')
    path = live_path(settings,plan)
    path.parent.mkdir(parents=True,exist_ok=True)
    # Retain immutable releases and serialize writers for this pointer only.
    with exclusive_file_lock(path.with_suffix('.lock'),timeout=180):
        current = load_live(reader,release)
        refs = current['refs']
        window_only = window is not None and progress is None and labels is None
        ref = progress or (refs['progress'] if window_only else checkpoint_months(settings,plan))
        new = reader.json(ref)
        previous = current['progress']['months']
        if any(new['months'][p]['core_reference']!=previous[p]['core_reference'] for p in previous.keys() & new['months'].keys()):
            raise ValueError('early_Core_publication_conflict')
        if previous.keys() - new['months'].keys():
            # A concurrently open month catalog may be omitted from a read-only
            # checkpoint. Preserve the stronger release until a superset is available.
            ref = refs['progress']
        refs['progress'] = ref
        if not window_only:
            refs['open'] = certify_months(settings,plan,progress=ref,previous=refs['open'])
        if window:
            body = reader.json(window)
            if body['plan']!=release['plan']:
                raise ValueError('cannot_publish_other_early_window')
            if window_only:
                check_window_sources(reader,body,current['open'])
            refs['windows'][body['period']] = window
        if labels:
            if reader.json(labels)['plan']!=plan['fingerprint']:
                raise ValueError('cannot_publish_other_early_labels')
            refs['labels'] = labels
        index = file_reference(settings,immutable_report(settings,'early_history_live',dict(
            kind='early_history_live_v1',plan=release['plan'],refs=refs)))
        if path.exists() and json.loads(path.read_bytes())==index:
            return index
        with NamedTemporaryFile(mode='w',encoding='utf8',dir=path.parent,delete=False) as handle:
            json.dump(index,handle,ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name,path)
        return index


def check_window_sources(reader,window,current_open):
    from .early_window import validate_window_statistics
    from .early_warmup import context_open_months, current_warmup
    original = reader.json(window['opened'])
    if (original['plan']!=current_open['plan'] or window['kind']!='early_open_window_v1'
            or window['research_ready'] is not False or window['period'] not in window['months']):
        raise ValueError('invalid_incremental_label_window')
    warmup = window.get('warmup')
    historical, current = original['monthly'], current_open['monthly']
    if warmup:
        plan = window['plan']
        if warmup!=current_warmup(reader,plan)[0]:
            raise ValueError('early_label_window_warmup_changed')
        historical = context_open_months(reader,plan,historical,warmup)
        current = context_open_months(reader,plan,current,warmup)
    for month in window['months']:
        reference = historical[month]
        active = current.get(month,{})
        if (not active.get('coverage_complete') or
                any(reference[k]!=active[k] for k in ('base_core','price_plan','open_selection'))):
            raise ValueError('early_label_window_Core_changed_'+month)
    rows = current_open['monthly'][window['period']]['security_days']
    selection = reader.json(window['labels'])
    quality = reader.json(selection['quality'])
    sources = [dict(period=m,selection=historical[m]['open_selection']) for m in window['months']]
    if (selection['research_ready'] is not False or quality['research_ready'] is not False
            or not quality['structural_pass'] or quality['target_period']!=window['period']
            or quality['source_versions']!=sources or not quality['window_plan']['calendar_complete']
            or quality['window_plan']['required_months']!=window['months']
            or quality['rows']!=rows or window['rows']!=rows or quality['horizon_statistics']!=window['statistics']):
        raise ValueError('label_partition_does_not_match_accepted_window')
    validate_window_statistics(window['statistics'],rows)


def register_window(settings,plan,window):
    """Merge a verified label window into the latest checkpoint without opening the download catalog."""
    return _publish_history(settings,plan,window=window)


def follow_worker(settings,plan,pid):
    """Publish completed months for an already-running worker after a publisher upgrade."""
    import psutil
    worker = psutil.Process(pid)
    args = worker.cmdline()
    if not any(token.replace('\\','/').endswith('scripts/early_history.py') for token in args) or 'run' not in args:
        raise ValueError('expected_active_early_history_worker')
    signature = None
    while True:
        # Read only snapshot directories in this plan. Open and validate the
        # monthly ledgers when the set of immutable snapshot names changes.
        current = tuple(sorted(
            str(path) for t in plan['tasks'] if t['kind']=='month' for path in
            (settings.core/'bulk_candidate'/t['campaign']/'snapshots').glob('*.json')))
        alive = worker.is_running()
        if current!=signature or not alive:
            try:
                index = publish_live(settings,plan)
            except FileExistsError as exc:
                if not exc.filename or Path(exc.filename).resolve()!=(settings.state/'writer.lock').resolve():
                    raise
                if not alive:
                    raise
                print('Shared snapshot writer busy; retaining previous release until next check.',flush=True)
                time.sleep(30)
                continue
            print('Published current history',index,flush=True)
            signature = current
        if not alive:
            return index
        time.sleep(30)
