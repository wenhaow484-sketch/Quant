"""Register a model for upcoming sessions and append only actually observed inputs and outcomes."""
import json
from pathlib import Path
from uuid import uuid4

import duckdb
import pandas as pd

from .forward_inputs import FACTORS, ReceiptSource, build_candidates, get_pool, identity_requests, price_requests, state_requests
from .frozen_source import implementation_record
from .lake import json_new, parquet_new, sha256
from .lab_implementation import capture_source,confirm_source
from .locking import exclusive_file_lock
from .market_cache import calendar_days
from .market_month import file_reference, immutable_report
from .prediction_archive import MissedDecision, actual_now, aware, capture_prediction, score_snapshot, verify_archive
from .published_experiments import PublicationReader, research_sources


def campaign_root(settings):
    return settings.reports/'forward_momentum_v1'


def opening(day):
    return pd.Timestamp(day).tz_localize('Asia/Shanghai')+pd.Timedelta(hours=9,minutes=30)


def close_available(day):
    return pd.Timestamp(day).tz_localize('Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)


def freeze_producer(settings,folder):
    source=capture_source(folder)
    cli=Path(__file__).resolve().parents[2]/'scripts/forward_momentum.py'
    copy=folder/source['snapshot']/'scripts'/cli.name
    with copy.open('xb') as output:
        output.write(cli.read_bytes())
    source['producer_cli']=file_reference(settings,copy)
    source['producer_cli_path']='scripts/forward_momentum.py'
    json_new(folder/'producer.json',source)
    return source,file_reference(settings,folder/'producer.json')


def enroll(settings):
    root=campaign_root(settings)
    with exclusive_file_lock(root/'enroll.lock'):
        path=root/'deployment.json'
        if path.exists():
            return registered(settings,PublicationReader(settings))[0]
        reader=PublicationReader(settings)
        comparison=reader.json(research_sources()['quarterly_v1']['comparison'])
        experiment=comparison['experiment']
        source=reader.json(experiment)
        if source['status']!='complete' or 'M0_expanding_quarterly' not in source['cells']:
            raise ValueError('quarterly_source_incomplete')
        now=aware(actual_now())
        models=[m for m in source['model_versions'] if m['feature_names']==FACTORS and m['feature_model']=='M0'
                and aware(m['actual_fit_completed_at'])<now and aware(m['fit_cutoff'])<now]
        model=max(models,key=lambda m:aware(m['fit_cutoff']))
        reader.file(model['model'])
        acceptance=reader.json(source['configuration']['inputs']['acceptance'])
        if not acceptance['pass']:
            raise ValueError('historical_source_incomplete')
        period=max(acceptance['monthly'])
        month=acceptance['monthly'][period]
        quality=reader.json(month['base_core']['quality'])
        cal_ref=quality['calendar_source']['reference']
        reader.calendar(cal_ref)
        days=calendar_days(settings,cal_ref,period)
        future=[i for i,d in enumerate(days) if i>=21 and opening(d)>now][:20]
        if len(future)!=20:
            raise ValueError('insufficient_verified_exchange_calendar')
        from .lab_data import LabInputs
        from .lab_store import source_pins
        data=LabInputs(settings,source_pins())
        mart=reader.json(data.marts[period])['partition']
        with duckdb.connect() as con:
            identity_date=con.execute('SELECT max(trade_date) FROM read_parquet(?)',
                                      [str(reader.file(mart))]).fetchone()[0]
        sessions=[dict(signal=days[i-1].date().isoformat(),decision=days[i].date().isoformat()) for i in future]
        deployment=dict(kind='forward_momentum_deployment_v1',registered_at=now.isoformat(),experiment=experiment,
            model=model['model'],model_version=model['model_version'],cell='M0_expanding_quarterly',features=FACTORS,
            fit_cutoff=model['fit_cutoff'],actual_fit_at=model['actual_fit_completed_at'],calendar=cal_ref,
            identity_panel=mart,identity_date=str(identity_date)[:10],sessions=sessions,
            valid_from=opening(sessions[0]['decision']).isoformat(),valid_through=opening(sessions[-1]['decision']).isoformat(),
            implementation=implementation_record(('forward_campaign.py','forward_inputs.py','prediction_archive.py')))
        json_new(path,deployment)
        return file_reference(settings,path)


def registered(settings,reader,ref=None):
    path=campaign_root(settings)/'deployment.json'
    known=file_reference(settings,path)
    if ref is not None and ref!=known:
        raise ValueError('forward_deployment_reference_mismatch')
    plan=reader.json(known)
    reader.calendar(plan['calendar'])
    cal=calendar_days(settings,plan['calendar'],plan['identity_date'][:7])
    stamp=aware(plan['registered_at'])
    slots=[i for i,d in enumerate(cal) if i>=21 and opening(d)>stamp][:20]
    sessions=[dict(signal=str(cal[i-1].date()),decision=str(cal[i].date())) for i in slots]
    if (len(sessions)!=20 or plan['sessions']!=sessions or plan['features']!=FACTORS or
            aware(plan['valid_from'])!=opening(sessions[0]['decision']) or
            aware(plan['valid_through'])!=opening(sessions[-1]['decision']) or
            aware(plan['actual_fit_at'])>=stamp or aware(plan['fit_cutoff'])>=stamp):
        raise ValueError('invalid_forward_registration')
    reader.file(plan['model'])
    return known,plan,cal


def window(calendar,signal):
    idx=calendar.get_loc(pd.Timestamp(signal))
    if idx<20 or idx+1>=len(calendar):
        raise ValueError('incomplete_momentum_calendar')
    return calendar[idx-20:idx+1],opening(calendar[idx+1])


def verify_snapshot(settings,reader,snapshot,model,*,preflight=False):
    ref,plan,calendar=registered(settings,reader,snapshot['deployment'])
    day=snapshot['signal_date']
    days,decision=window(calendar,day)
    scheduled=any(s['signal']==day and opening(s['decision'])==decision for s in plan['sessions'])
    if ((not preflight and (not scheduled or aware(plan['registered_at'])>=decision))
            or model['model']!=plan['model'] or model['model_version']!=plan['model_version']
            or snapshot['experiment']!=plan['experiment'] or snapshot['cell']!=plan['cell']
            or aware(snapshot['planned_decision_at'])!=decision
            or aware(snapshot['created_at'])<aware(plan['registered_at'])
            or snapshot['calendar_dates']!=calendar.strftime('%Y-%m-%d').tolist()):
        raise ValueError('forward_model_or_calendar_outside_deployment')
    expected,stats=build_candidates(reader,plan,days,decision,snapshot['state_receipts'],snapshot['price_receipts'],
                                    snapshot.get('listing_receipts',[]))
    if 'producer_source' in snapshot:
        source=reader.json(snapshot['producer_source'])
        reader.file(source['producer_cli'])
        base=reader.file(snapshot['producer_source']).parent/source['snapshot']
        from .config import within_root
        for name,digest in source['files_sha256'].items():
            reader.file(dict(path=within_root(base,name).relative_to(settings.warehouse).as_posix(),sha256=digest))
    elif not preflight:
        raise ValueError('missing_incremental_producer_source')
    if (any(snapshot[k]!=v for k,v in stats.items())
            or aware(snapshot['available_at'])!=aware(stats['data_retrieved_at'])
            or aware(snapshot['data_cutoff_at'])!=close_available(day)-pd.Timedelta(minutes=1)):
        raise ValueError('incremental_receipt_evidence_mismatch')
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        stored=con.read_parquet(str(reader.file(snapshot['candidates']))).df()
    for k in ('feature_available_at','earliest_decision_at'):
        for frame in (expected,stored):
            frame[k]=pd.to_datetime(frame[k],utc=True).dt.as_unit('us')
    pd.testing.assert_frame_equal(expected,stored,check_dtype=False,check_exact=True)


def collect_day(settings,signal,*,preflight=False):
    reader=PublicationReader(settings)
    ref,plan,calendar=registered(settings,reader)
    days,decision=window(calendar,signal)
    now=aware(actual_now())
    if now<close_available(signal) or (not preflight and signal not in [s['signal'] for s in plan['sessions']]):
        raise ValueError('signal_not_due')
    root=campaign_root(settings)
    with exclusive_file_lock(root/'daily.lock'):
        if not preflight:
            for item in verify_archive(settings):
                record=item['record']
                if (record.get('deployment')==ref and record.get('record_mode')=='prospective'
                        and aware(record['planned_decision_at'])==decision):
                    return dict(status='on_time',event=item['reference'],reused=True)
        folder=root/('preflight' if preflight else 'attempts')/signal/uuid4().hex
        retry=not preflight and any(folder.parent.glob('*/start.json'))
        folder.mkdir(parents=True,exist_ok=False)
        attempt=dict(signal=signal,planned_decision_at=decision.isoformat(),started_at=now.isoformat(),deployment=ref)
        json_new(folder/'start.json',attempt)
        try:
            source_code,source_ref=freeze_producer(settings,folder)
            with ReceiptSource(settings,refresh=retry) as provider:
                states=provider.fetch(state_requests(days))
                pool=get_pool(reader,days,states)
                current=pool.loc[pool.trade_date.eq(days[-1])&pool.entry_candidate&~pool.is_st]
                _,needed=identity_requests(reader,plan,days,pool)
                listings=provider.fetch(needed)
                prices=provider.fetch(price_requests(days,sorted(current.stock_code)))
            frame,stats=build_candidates(reader,plan,days,decision,states,prices,listings)
            confirm_source(source_code)
            if sha256(Path(__file__).resolve().parents[2]/source_code['producer_cli_path'])!=source_code['producer_cli']['sha256']:
                raise ValueError('producer_changed_during_capture')
            parquet_new(frame,folder/'candidates.parquet')
            created=aware(actual_now())
            snap=dict(schema_version=1,kind='prediction_input_snapshot_v1',status='complete',mode='incremental',
                deployment=ref,signal_date=signal,data_cutoff_at=(close_available(signal)-pd.Timedelta(minutes=1)).isoformat(),
                available_at=stats['data_retrieved_at'],created_at=created.isoformat(),planned_decision_at=decision.isoformat(),
                model_version=plan['model_version'],experiment=plan['experiment'],cell=plan['cell'],
                candidates=file_reference(settings,folder/'candidates.parquet'),calendar_dates=calendar.strftime('%Y-%m-%d').tolist(),
                validation_status='verified_incremental_snapshot',quality_gaps=[],state_receipts=states,price_receipts=prices,
                listing_receipts=listings,producer_source=source_ref,
                implementation=implementation_record(('forward_inputs.py','forward_campaign.py','forward_evaluation.py','prediction_archive.py','lake.py')),
                sources=list(reader.inputs.values()),**stats)
            json_new(folder/'snapshot.json',snap)
            snap_ref=file_reference(settings,folder/'snapshot.json')
            result=dict(status='preflight' if preflight else 'late',snapshot=snap_ref,candidates=len(frame),
                        data_retrieved_at=stats['data_retrieved_at'])
            if not preflight and created<decision:
                try:
                    event=capture_prediction(settings,dict(schema_version=1,snapshot=snap_ref,mode='prospective'))
                    result.update(status='on_time',event=event)
                except MissedDecision:
                    result.update(status='late',reason='decision_passed_during_capture')
            if result['status'] in ('late','preflight'):
                from .experiment_plan import ExperimentPlan
                source=reader.json(plan['experiment'])
                model=next(m for m in source['model_versions'] if m['model_version']==plan['model_version'])
                verify_snapshot(settings,reader,snap,model,preflight=preflight)
                scores=score_snapshot(reader,source,model,frame,ExperimentPlan.from_record(source['configuration']))
                output=folder/(result['status']+'_scores.parquet')
                parquet_new(scores,output)
                result.update(scores=file_reference(settings,output),generated_at=actual_now().isoformat())
        except Exception as error:
            reason=getattr(error,'category',None) or type(error).__name__
            if isinstance(error,ValueError) and str(error).isascii() and str(error).replace('_','').isalnum():
                reason=str(error)
            result=dict(status='missing',reason=reason)
            json_new(folder/'result.json',attempt|result|dict(completed_at=actual_now().isoformat()))
            raise
        json_new(folder/'result.json',attempt|result|dict(completed_at=actual_now().isoformat()))
        return result


def campaign_status(settings):
    ref,plan,calendar=registered(settings,PublicationReader(settings))
    now=aware(actual_now())
    events=verify_archive(settings)
    recorded={aware(e['record']['planned_decision_at']):e for e in events
              if e['record'].get('deployment')==ref and e['record'].get('record_mode')=='prospective'}
    rows=[]
    for session in plan['sessions']:
        deadline=opening(session['decision'])
        results=[json.loads(p.read_text(encoding='utf8')) for p in
                 (campaign_root(settings)/'attempts'/session['signal']).glob('*/result.json')]
        late=any(v['status']=='late' for v in results)
        status=('on_time' if deadline in recorded else 'late' if late else 'missing' if now>=deadline
                else 'due' if now>=close_available(session['signal']) else 'pending')
        latest=max(results,key=lambda r:r.get('completed_at',''),default={})
        event=recorded.get(deadline)
        facts=event['record'] if event else latest
        rows.append(session|dict(status=status,attempts=len(results),event=event['reference'] if event else None,
            received_at=facts.get('data_retrieved_at'),generated_at=facts.get('generated_at_utc',facts.get('generated_at')),
            candidates=facts.get('candidate_count',facts.get('candidates')),last_issue=latest.get('reason')))
    evaluated={e['record']['prediction_event']['sha256'] for e in events if e['record']['kind']=='prediction_evaluation_v1'}
    for row in rows:
        row['evaluated']=bool(row['event'] and row['event']['sha256'] in evaluated)
    return dict(deployment=ref,expected=len(rows),sessions=rows,as_of=now.isoformat(),
        counts={s:sum(r['status']==s for r in rows) for s in ('on_time','late','missing','due','pending')})


def publish_status(settings):
    result=campaign_status(settings)
    ref=file_reference(settings,immutable_report(settings,'forward_campaign_status',result))
    stamp=aware(result['as_of']).tz_convert('UTC').strftime('%Y%m%dT%H%M%S%fZ')
    path=campaign_root(settings)/'status'/(stamp+'.json')
    path.parent.mkdir(parents=True,exist_ok=True)
    json_new(path,ref)
    return ref
