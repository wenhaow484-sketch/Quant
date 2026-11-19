"""Extend verified monthly inputs without modifying the existing research sample."""
import json

import duckdb

from .config import PROJECT_ROOT
from .bulk_month import fingerprint, month_settings
from .bulk_tasks import MAX_TASK_ATTEMPTS
from .cross_storage import core_reference
from .early_history_quota import QUOTA, run_with_quota, wait_until
from .history_plan import make_history_plan, validate_core_evidence
from .history_runner import history_catalog, open_history, resume_history, run_history
from .market_cache import combined_calendar
from .market_month import file_reference, immutable_report, read_json_reference
from .post_open_core import open_bridge
from .published_experiments import PublicationReader
from .provider import ProviderError
from .request_control import RequestController


TRANSIENT = ('interface_exception','network_or_timeout','interrupted','rate_limit')


def make_plan(settings):
    reader = PublicationReader(settings)
    selection = json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_bytes())
    acceptance_pin = json.loads((PROJECT_ROOT/'config/research_reference_v1.json').read_bytes())['inputs']['acceptance']
    accepted = reader.json(acceptance_pin)
    original = reader.json(accepted['history_plan'])
    seeds = {k:original['seeds'][k] for k in ('unit_contract','lifecycle_evidence')}
    months = {}
    for pin in selection['early_months']:
        pilot = reader.json(pin)
        if not pilot['open_pass'] or pilot['rows'] != pilot['verified_open']:
            raise ValueError('early_pilot_not_verified')
        months[pilot['period']] = dict(core_reference=pilot['core'],price_plan=pilot['price_plan'])
    for month in ('2021-01','2021-02'):
        old = accepted['monthly'][month]
        months[month] = dict(core_reference=old['base_core'],price_plan=old['price_plan'],bootstrap=old['bootstrap'])
    # February supplies the following 20-day label window across the end of December.
    return make_history_plan(settings, seeds | {'months':months}, start='2012-01',end='2021-02')


def status(settings,plan):
    path=history_catalog(settings,plan)
    if not path.exists():
        return {'plan':plan['history_id'],'initialized':False}
    with duckdb.connect(str(path),read_only=True) as con:
        jobs=con.execute('SELECT job_id,state,reason FROM history_jobs ORDER BY job_id').fetchall()
    return {'plan':plan['history_id'],'initialized':True,'states':{job:(state,reason) for job,state,reason in jobs}}


def stage_jobs(plan, stage):
    if stage=='canaries':
        # The migration seam and first month of each earlier market regime can
        # qualify independently while the subsequent months continue in order.
        return ['month:'+m for m in ('2020-12','2015-01','2012-01')]
    if stage=='joins':
        bridges=[task['job_id'] for task in plan['tasks'] if task['kind']=='bridge']
        marts=[task['job_id'] for task in plan['tasks'] if task['kind']=='mart' and task['period']<'2021-01']
        ids=bridges+marts
    else:
        first=int(stage)
        ids=[task['job_id'] for task in plan['tasks'] if task['kind']=='month' and
             first<=int(task['period'][:4])<=first+2]
    return ids


def snapshot(settings, plan, jobs):
    # Readers use the immutable report without opening the active writer's DuckDB.
    months = {key[6:]: {'state': record['state'], **record['payload']}
              for key, record in jobs.items() if key.startswith('month:') and
              record['state'] in ('COMPLETED','REUSED')}
    states = {key: {'state': rec['state'], 'reason': rec['reason']} for key,rec in jobs.items()}
    record = dict(kind='early_history_progress_v1',history_id=plan['history_id'],
                  plan_fingerprint=plan['fingerprint'],months=months,jobs=states,research_ready=False)
    return file_reference(settings,immutable_report(settings,'early_history_progress',record))


def checkpoint_months(settings, plan):
    """Read committed monthly publications even while the scheduler holds its separate catalog."""
    jobs = {}
    for task in plan['tasks']:
        if task['kind'] != 'month':
            continue
        if task.get('reuse'):
            jobs[task['job_id']] = dict(state='REUSED',reason=None,payload=task['reuse'])
            continue
        catalog = settings.state/(task['campaign']+'.duckdb')
        if not catalog.exists():
            continue
        try:
            with duckdb.connect(str(catalog),read_only=True) as con:
                tables = {v[0] for v in con.execute('SHOW TABLES').fetchall()}
                if not {'month_publications','collection_budget_binding','month_plans'} <= tables:
                    continue
                bound = con.execute('SELECT scope_json FROM collection_budget_binding WHERE campaign=?',
                                    [task['campaign']]).fetchone()
                if not bound or json.loads(bound[0])['history_id'] != plan['history_id']:
                    continue
                ids = con.execute('SELECT publication_id FROM month_publications').fetchall()
                if len(ids) != 1:
                    continue
                market_plan = json.loads(con.execute('SELECT plan_json FROM month_plans WHERE campaign=?',
                                         [task['campaign']]).fetchone()[0])
        except duckdb.IOException as exc:
            if 'another process' not in str(exc) and 'used by' not in str(exc) and '进程' not in str(exc):
                raise
            continue
        core = core_reference(settings,market_plan,ids[0][0])
        validate_core_evidence(settings,core)
        path = settings.reports/('market_month_prices_'+fingerprint(market_plan)+'.json')
        ref = file_reference(settings,path)
        if json.loads(path.read_bytes()) != market_plan:
            raise ValueError('published_month_plan_mismatch')
        jobs[task['job_id']] = dict(state='COMPLETED',reason=None,payload={
            'core_reference':core,'price_plan':ref,'bootstrap':market_plan['bootstrap']})
    return snapshot(settings,plan,jobs)


def failed_request(settings, record):
    if record['state']!='PAUSED' or record['reason'] not in TRANSIENT or not record['payload'].get('bootstrap'):
        return None
    parent = read_json_reference(settings,record['payload']['bootstrap'])
    with duckdb.connect(str(month_settings(settings,parent).catalog),read_only=True) as con:
        return con.execute("""SELECT task_id FROM download_tasks WHERE campaign=? AND status='FAILED'
            AND raw_batch_id IS NULL AND category=? AND attempts<? ORDER BY priority,task_id LIMIT 1""",
            [parent['campaign'],record['reason'],MAX_TASK_ATTEMPTS]).fetchone()


def seed_seam(settings,plan,reader):
    """Recheck the old Jan/Feb open proofs for the same Core under this plan's calendar."""
    accepted = reader.json(json.loads((PROJECT_ROOT/'config/research_reference_v1.json').read_bytes())['inputs']['acceptance'])
    periods = ('2021-01','2021-02')
    frozen = [accepted['monthly'][m] for m in periods]
    if any(item['base_core'] != plan['seeds']['months'][m]['core_reference'] for m,item in zip(periods,frozen)):
        raise ValueError('seed_seam_Core_mismatch')
    cal = reader.json(frozen[0]['price_plan'])['calendar_reference']
    days = combined_calendar(settings,[cal],periods)
    refs = [item['open_selection'] for item in frozen]
    out,cache = [],{}
    for ref in accepted['completed_open_close_boundaries']['2021-01:2021-02']['open_evidence']:
        old = reader.json(ref)
        if old['core_references'] != refs or not old['pass']:
            raise ValueError('seed_seam_open_version_mismatch')
        checked = open_bridge(settings,refs,old['probe_reference'],days,core_cache=cache)
        out.append(file_reference(settings,immutable_report(settings,'early_seed_open_bridge',checked)))
    return out


def run_stage(settings,plan,stage,verify_alias,*,wait_on_quota=False):
    ids = stage_jobs(plan, stage)
    cached_bridges = []
    if stage=='joins':
        # The 2021 seam reuses Core instead of running discovery, so bind the
        # corresponding verified calendar receipt from its frozen price plan.
        reader = PublicationReader(settings)
        release = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
        from .early_history_live import load_live
        for saved in load_live(reader,release)['windows'].values():
            if saved['plan']!=release['plan'] or reader.json(saved['plan'])['fingerprint']!=plan['fingerprint']:
                raise ValueError('supplementary_bridge_plan_version_differs')
            cached_bridges.extend(saved['close_bridges'])
        for ref in release.get('seams',[]):
            saved = reader.json(ref)
            if saved['plan']!=release['plan'] or not saved['passed'] or reader.json(saved['plan'])!=plan:
                raise ValueError('historical_seam_version_differs')
            cached_bridges.append(saved['close_bridge'])
        with open_history(settings,plan) as store:
            for month,seed in sorted(plan['seeds']['months'].items()):
                if month[:4] not in store.calendars():
                    store.bind_calendar(month[:4],reader.json(seed['price_plan'])['calendar_reference'])
        from .history_seam_reuse import reuse_market_seams
        reuse_market_seams(settings,plan)
    # A financial-quality stop in one month must not starve unrelated months.
    # Each iteration releases DuckDB and publishes a content-addressed progress record.
    for job in ids:
        if job=='bridge:2021-01:2021-02':
            cached_bridges.extend(seed_seam(settings,plan,reader))
        extra = {'prior_bridge_results':cached_bridges} if job.startswith('bridge:') else {}
        def execute():
            return run_with_quota(settings,plan,job,lambda:run_history(
                settings,plan,selected_jobs=[job],post_open=True,**extra),wait_on_quota)
        result = execute()
        current = result['jobs'][job]
        while job.startswith('month:') and (request := failed_request(settings,current)):
            # Only a failed request with no Raw and an unused official retry can resume.
            resume_history(settings,plan,job,retry_task=request[0])
            result = execute()
            current = result['jobs'][job]
        if job.startswith('mart:') and current['reason']=='required_boundary_pending':
            resume_history(settings,plan,job)
            result = execute()
            current = result['jobs'][job]
        while current['state']=='PAUSED' and (current['reason']=='confirmed_code_backfill' or
               current['reason'] in {'alias_evidence_unresolved:'+v for v in set(TRANSIENT)|QUOTA}):
            attempts = current['payload'].get('early_alias_attempts',0)
            if attempts>=MAX_TASK_ATTEMPTS:
                break
            try:
                ref = verify_alias(settings,current['payload']['bootstrap'],True)
            except (ValueError,ProviderError) as exc:
                category = exc.category if isinstance(exc,ProviderError) else str(exc)
                with open_history(settings,plan) as store:
                    store.event(dict(kind='early_alias_probe_failed',job=job,reason=category))
                    charge_attempt = category not in {'client_daily_limit','client_rate_limit','client_cooldown'}
                    store.set_job(job,'PAUSED',current['payload']|{'early_alias_attempts':attempts+int(charge_attempt)},
                                  reason='alias_evidence_unresolved:'+category)
                    result['jobs'] = store.jobs()
                current = result['jobs'][job]
                if category in QUOTA:
                    if not wait_on_quota:
                        break
                    wait_until(RequestController(settings).next_retry_at(category))
            else:
                resume_history(settings,plan,job,identity_resolution=ref)
                result = execute()
                current = result['jobs'][job]
        progress = snapshot(settings,plan,result['jobs'])
        if current['state'] in ('COMPLETED','REUSED'):
            from .early_history_live import publish_live
            publish_live(settings,plan,progress=progress)
        print(job, current['state'], current['reason'], progress, flush=True)
        if current['reason'] in ('client_daily_limit','client_cooldown','client_rate_limit','rate_limit','authentication'):
            break
    remaining = {job:result['jobs'][job]['reason'] for job in ids
                 if result['jobs'][job]['state'] not in ('COMPLETED','REUSED')}
    return dict(stage=stage,complete=not remaining,remaining=remaining,progress=progress,
                stop=result['stopped_reason'],business_calls=result['global_used'])
