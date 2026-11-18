"""Offline, versioned post-adjusted open verification for the early monthly collections."""
import json
from pathlib import PureWindowsPath
import time
import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .early_history import checkpoint_months
from .early_rules import POLICY as BAND_POLICY, audit_bands
from .cross_storage import build_selected_mart,publish_cross_month,read_core_reference
from .history_runner import history_catalog
from .lake import sha256
from .market_cache import combined_calendar
from .market_month import file_reference, immutable_report
from .open_returns import window_requirements
from .open_returns_storage import build_open_mart, publish_open_mart, query_open_mart
from .post_open_core import build_open_core,open_bridge,publish_open_core,read_open_core
from .published_experiments import PublicationReader


def source_hashes():
    return {k:sha256(PROJECT_ROOT/'src/quant_core'/k) for k in ('early_open.py','early_rules.py','post_open_core.py')}


# Bind the loaded interpreter to the files present at import; a later checkout
# or upgrade must restart this producer before it can attest to a new revision.
LOADED_PRODUCER = source_hashes() | {'price_band_policy':BAND_POLICY}


def checked_producer():
    if LOADED_PRODUCER != source_hashes() | {'price_band_policy':BAND_POLICY}:
        raise ValueError('restart_early_open_producer_after_code_change')
    return LOADED_PRODUCER


def publish_open_after_writer(settings,frame,report,*,timeout=180):
    deadline = time.monotonic()+timeout
    while True:
        try:
            return publish_open_core(settings,frame,report)
        except FileExistsError as exc:
            if not exc.filename or PureWindowsPath(exc.filename)!=PureWindowsPath(settings.state/'writer.lock'):
                raise
            if time.monotonic()>=deadline:
                raise
            time.sleep(.5)


def certify_months(settings,plan,*,progress=None,previous=None):
    reader = PublicationReader(settings)
    progress = progress or checkpoint_months(settings,plan)
    completed = reader.json(progress)['months']
    acceptance = json.loads((PROJECT_ROOT/'config/research_reference_v1.json').read_bytes())['inputs']['acceptance']
    old = reader.json(acceptance)['monthly']
    producer = checked_producer()
    prior = reader.json(previous) if previous else {}
    reusable = prior.get('monthly',{}) if prior.get('producer')==producer and prior.get('plan')==plan['fingerprint'] else {}
    months = {}
    for month, item in sorted(completed.items()):
        base = item['core_reference']
        if month in reusable and reusable[month]['base_core']==base and reusable[month]['price_plan']==item['price_plan']:
            months[month] = reusable[month]
            continue
        if month in old:
            selection = old[month]['open_selection']
            if reader.json(selection)['base_core'] != base:
                raise ValueError('open_seed_core_version_differs')
            tables, report, quality = read_open_core(settings,selection)
        else:
            quality = reader.json(base['quality'])
            raw_refs = []
            for row in {s['batch_id']:s for s in quality['inputs']}.values():
                meta = reader.json(dict(path=row['manifest_path'],sha256=row['manifest_sha256']))
                if meta['method'] == 'get_stock_daily_post':
                    record = {k:meta[k] for k in ('batch_id','request_key','method','fetched_at')}
                    record.update({k:row[k] for k in ('manifest_path','manifest_sha256')})
                    raw_refs.append(dict(method=meta['method'],params=meta['params'],record=record))
            frame,report = build_open_core(settings,base,raw_refs)
            selection = publish_open_after_writer(settings,frame,report) if report['financial_pass'] else None
            tables,_ = read_core_reference(settings,base)
        months[month] = dict(base_core=base,price_plan=item['price_plan'],open_selection=selection,
            security_days=report['expected_security_days'],verified_open=report['verified_open_rows'],
            financial_pass=report['financial_pass'],coverage_complete=report['coverage_complete'],
            status_counts=report['status_counts'],open_conflicts=report['financial_conflict_keys'],
            structural_pass=quality['structural_pass'],rules=audit_bands(tables['daily_prices'],tables['status_daily']))
        print('Open',month,report['verified_open_rows'],'/',report['expected_security_days'],flush=True)
    return file_reference(settings,immutable_report(settings,'early_history_open',dict(
        kind='early_history_open_v1',plan=plan['fingerprint'],progress=progress,seed_acceptance=acceptance,
        monthly=months,producer=checked_producer(),research_ready=False)))


def feature_reference(settings,period,job):
    path = settings.state/('cross_month_'+period.replace('-','')+'.duckdb')
    with duckdb.connect(str(path),read_only=True) as con:
        row = con.execute('SELECT manifest_path,manifest_sha256,quality_path,quality_sha256 FROM mart_publications '
                          'WHERE publication_id=?',[job['publication_id']]).fetchone()
    if not row or job['quality'] != dict(path=PureWindowsPath(row[2]).as_posix(),sha256=row[3]):
        raise ValueError('feature_quality_version_mismatch')
    return dict(publication_id=job['publication_id'],catalog=path.relative_to(settings.warehouse).as_posix(),
                manifest=dict(path=PureWindowsPath(row[0]).as_posix(),sha256=row[1]),quality=job['quality'])


def open_window(settings,period,calendar,months,job,close_bridges):
    """Only rebuild the feature selection when open(T+h+1) needs a longer source window."""
    required = window_requirements(calendar,period)['required_months']
    versions = [months[m]['base_core'] for m in required]
    if versions==job['source_versions']:
        return feature_reference(settings,period,job)
    bundle = file_reference(settings,immutable_report(settings,'early_window_close_bridges',dict(
        kind='adjusted_bridge_bundle_v1',source_versions=versions,results=close_bridges)))
    frame,quality = build_selected_mart(settings,versions,calendar,target_period=period,bridge_reference=bundle)
    published = publish_cross_month(settings,frame,quality,backup_before_update=True)
    return feature_reference(settings,period,dict(publication_id=published['publication_id'],
                             quality=file_reference(settings,published['quality_report'])))


def certify_labels(settings,plan):
    """Use independently acquired bridge opens before publishing T+1 through T+h+1 quotes."""
    from .early_history_live import load_live
    reader = PublicationReader(settings)
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    prior = load_live(reader,pins)['refs']['open']
    open_ref = certify_months(settings,plan,previous=prior)
    months = reader.json(open_ref)['monthly']
    with duckdb.connect(str(history_catalog(settings,plan)),read_only=True) as con:
        calendars = {k:json.loads(v) for k,v in con.execute('SELECT year,reference_json FROM history_calendars').fetchall()}
        jobs = {k:(s,json.loads(p),why) for k,s,p,why in con.execute(
            'SELECT job_id,state,payload,reason FROM history_jobs').fetchall()}
    outcomes = {}
    for task in plan['tasks']:
        if task['kind'] != 'mart' or task['period'] >= '2021-01':
            continue
        period = task['period']
        state,job,reason = jobs[task['job_id']]
        if state not in ('COMPLETED','REUSED'):
            outcomes[period] = dict(state=state,reason=reason or 'feature_window_not_yet_verified')
            continue
        available = [m for m in task['context_months'] if m in months]
        days = combined_calendar(settings,[calendars[y] for y in sorted({m[:4] for m in available})],
                                 [min(available),max(available)])
        window = window_requirements(days,period)
        required = window['required_months']
        if window['calendar_right_sessions_missing'] or not all(months.get(m,{}).get('open_selection') for m in required):
            outcomes[period] = dict(state='BLOCKED',reason='open_Core_or_forward_calendar_evidence_pending')
            continue
        open_inputs = [months[m]['open_selection'] for m in required]
        try:
            bridges,close_bridges = [],[]
            cache = {}
            for left,right in zip(required,required[1:]):
                bridge_state,payload,_ = jobs['bridge:'+left+':'+right]
                if bridge_state not in ('COMPLETED','REUSED') or not payload.get('report_reference'):
                    raise ValueError('open_window_independent_boundary_pending')
                verified = reader.json(payload['report_reference'])
                close_bridges.append(payload['report_reference'])
                if not verified['pass'] or verified['plan']['source_versions'] != [months[p]['base_core'] for p in (left,right)]:
                    raise ValueError('bridge_bound_to_different_Core')
                for probe in verified['raw_references']:
                    proof = open_bridge(settings,[months[p]['open_selection'] for p in (left,right)],probe,days,core_cache=cache)
                    bridges.append(file_reference(settings,immutable_report(settings,'early_open_bridge',proof)))
            features = open_window(settings,period,days,months,job,close_bridges)
            frame,quality = build_open_mart(settings,core_references=open_inputs,feature_selection=features,
                                            calendar=days,bridge_references=bridges)
            ref = publish_open_mart(settings,frame,quality)
        except ValueError as exc:
            outcomes[period] = dict(state='BLOCKED',reason=str(exc),source_versions=job['source_versions'])
            continue
        outcomes[period] = dict(state='COMPLETED',open_mart=ref,bridges=bridges,horizons=quality['horizon_statistics'],
                                window=quality['window_plan'],security_days=len(frame))
    seam = []
    for ref in outcomes.get('2020-12',{}).get('bridges',[]):
        bridge = reader.json(ref)
        if bridge['periods']==['2020-12','2021-01'] and bridge['pass'] and bridge['verified_keys']>0:
            seam.append(ref)
    close_ref = jobs['bridge:2020-12:2021-01'][1].get('report_reference')
    if seam and close_ref:
        close = reader.json(close_ref)
        proofs = [reader.json(ref) for ref in seam]
        expected = {r['record']['batch_id'] for r in close['raw_references']}
        observed = {p['probe_reference']['record']['batch_id'] for p in proofs}
        periods = ('2020-12','2021-01')
        if (not close['pass'] or close['plan']['source_versions']!=[months[p]['base_core'] for p in periods]
                or any(p['core_references']!=[months[m]['open_selection'] for m in periods] for p in proofs)
                or observed!=expected or sum(p['verified_keys'] for p in proofs)<close['plan']['expected_keys']):
            seam = []
    record = dict(
        kind='early_history_labels_v1',plan=plan['fingerprint'],open_publication=open_ref,
        months=outcomes,seam=seam,seam_close=close_ref,research_ready=False)
    record['complete'] = labels_complete(record,plan)
    return file_reference(settings,immutable_report(settings,'early_history_labels',record))


def labels_complete(record,plan):
    expected = {str(m) for m in pd.period_range('2012-01','2020-12',freq='M')}
    if (record.get('plan')!=plan['fingerprint'] or not record.get('seam') or not record.get('seam_close') or
            set(record.get('months',{}))!=expected):
        return False
    for item in record['months'].values():
        if item.get('state')!='COMPLETED' or not item.get('open_mart') or not item.get('security_days',0):
            return False
        stats = item.get('horizons',{})
        if set(stats)!={'5','10','20'} or any(v['rows']!=item['security_days'] or v['valid']<0 or v['missing']<0 or
                v['valid']+v['missing']!=v['rows'] or sum(v['status_counts'].values())!=v['rows']
                or v['status_counts'].get('calendar_right_boundary',0) or v['status_counts'].get('missing_selected_month_context',0)
                for v in stats.values()):
            return False
    return True


def verify_release(settings):
    from .early_history_live import load_live
    reader = PublicationReader(settings)
    release = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    view = load_live(reader,release)
    sums = {}
    for month,item in view['open']['monthly'].items():
        if not item['open_selection']:
            sums[month] = {'state':'blocked','verified':0}
            continue
        tables,quality,_ = read_open_core(settings,item['open_selection'])
        marks = tables['post_open']
        verified = int(marks.open_post_verified.sum())
        if len(marks)!=item['security_days'] or verified!=item['verified_open'] or quality['base_core']!=item['base_core']:
            raise ValueError('early_open_counts_differ')
        sums[month] = {'state':'checked','verified':verified}
    counts = {}
    windows = {p:(w['labels'],w['statistics']) for p,w in view['windows'].items()}
    if view['labels']:
        for p,v in view['labels']['months'].items():
            if v['state']=='COMPLETED':
                windows[p]=(v['open_mart'],v['horizons'])
    for period,(ref,statistics) in windows.items():
        counts[period] = {}
        for h in (5,10,20):
            observed = query_open_mart(settings,ref,f"""SELECT count(*) AS rows,count_if(label_open_post_valid_{h}) valid,
                count(label_open_post_{h}) finite_quotes,
                count_if(label_open_post_valid_{h} AND (
                    label_open_post_entry_date IS NULL OR label_open_post_exit_date_{h} IS NULL OR
                    label_open_post_available_at_{h} IS NULL OR label_open_post_entry_date <= trade_date OR
                    label_open_post_exit_date_{h} <= label_open_post_entry_date OR NOT isfinite(label_open_post_{h}))) bad
                FROM open_mart.dataset""").iloc[0]
            report = statistics[str(h)]
            if (observed['rows']!=report['rows'] or observed['valid']!=report['valid'] or
                    observed['finite_quotes']!=report['valid'] or observed['bad']!=0):
                raise ValueError('early_label_value_or_maturity_mismatch')
            counts[period][str(h)]=int(observed['valid'])
    return dict(months=sums,validated_labels=counts,research_ready=False)
