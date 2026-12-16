"""Collect and register the provider-verified December 2011 lookback month."""

import json

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.early_history import checkpoint_months, failed_request
from quant_core.early_history_quota import run_with_quota
from quant_core.early_open import certify_months
from quant_core.early_warmup import current_warmup, register_warmup
from quant_core.history_plan import make_history_plan, save_history_plan
from quant_core.history_runner import resume_history, run_history
from quant_core.locking import exclusive_file_lock
from quant_core.infra.artifacts import file_reference
from quant_core.market_seams import market_batch
from quant_core.infra.publication import PublicationReader
from quant_core.identity_alias import verify_alias


PERIOD = '2011-12'
JOB = 'month:'+PERIOD


def collect_month(settings, plan):
    def run():
        result = run_with_quota(settings,plan,JOB,lambda:run_history(
            settings,plan,selected_jobs=[JOB],post_open=True),True)
        return result['jobs'][JOB]

    state = run()
    if state['state']=='PAUSED' and state['reason']=='confirmed_code_backfill':
        identity = verify_alias(settings,state['payload']['bootstrap'],True)
        resume_history(settings,plan,JOB,identity_resolution=identity)
        state = run()
    while request := failed_request(settings,state):
        resume_history(settings,plan,JOB,retry_task=request[0])
        state = run()
    return state


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('--write',action='store_true',help='collect and register the warmup month')
    parser.add_argument('--baseline-sha',help='pin a pre-warmup market release for comparisons')
    args = parser.parse_args()
    settings = load_settings()
    reader = PublicationReader(settings)
    plan_ref = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())['plan']
    seeds = reader.json(plan_ref)['seeds']
    plan = make_history_plan(settings,{key:seeds[key] for key in ('unit_contract','lifecycle_evidence')},
                             start=PERIOD,end=PERIOD)
    if not args.write:
        print(json.dumps(dict(dry_run=True,month=PERIOD,history_id=plan['history_id'])))
        return 0
    lock = settings.state/(plan['history_id']+'.scheduler.lock')
    with exclusive_file_lock(lock):
        ref, record = current_warmup(reader,plan_ref)
        if ref:
            if args.baseline_sha and record['baseline']['sha256']!=args.baseline_sha:
                raise ValueError('registered_warmup_baseline_mismatch')
            print(json.dumps(dict(state='registered',warmup=ref)))
            return 0
        baseline = market_batch(settings,args.baseline_sha)[1] if args.baseline_sha else None
        collection = file_reference(settings,save_history_plan(settings,plan))
        state = collect_month(settings,plan)
        if state['state'] not in ('COMPLETED','REUSED'):
            print(json.dumps(dict(state=state['state'],reason=state['reason'],plan=collection),ensure_ascii=False))
            return 2
        opened = certify_months(settings,plan,progress=checkpoint_months(settings,plan))
        month = reader.json(opened)['monthly'][PERIOD]
        ref = register_warmup(settings,month['base_core'],month['price_plan'],month['open_selection'],baseline=baseline)
        print(json.dumps(dict(state='registered',warmup=ref,plan=collection,open=opened),ensure_ascii=False))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
