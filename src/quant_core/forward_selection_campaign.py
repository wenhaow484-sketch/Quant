"""Separately register and score prospective, same-population shadow accounts."""
import hashlib
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .cross_section import transform_features
from .experiment_runner import key_bytes
from .experiment_samples import KEYS
from .forward_campaign import close_available, opening, registered
from .forward_finance_inputs import finance_root, receive_due
from .forward_finance_quality import latest_review, review_inputs
from .forward_shadow import account_status, execution_policy, process_shadow
from .forward_shadow_release import frozen_function
from .lab_data import LabInputs, save_frame, save_json
from .lab_implementation import capture_source, confirm_source
from .lab_spec import contract, resolved
from .lab_store import source_pins
from .lab_training import control_scores
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .prediction_archive import actual_now, aware, MissedDecision
from .infra.publication import PublicationReader
from .top4_ranking import rank_candidates


METHODS = ['XGBoost','Ridge','IdentityHash']
FACTORS = ['mom_5','mom_10','mom_20','bp','ep']
SCORING_SOURCE = ('forward_selection_campaign.py','cross_section.py','lab_training.py','top4_ranking.py','lab_spec.py')


def resources(reader):
    pins=json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_bytes())
    historical=reader.json(pins['historical'])
    members={}
    for name in METHODS:
        ref=historical['sources'][name]
        published=reader.json(ref)['results'][0]
        model=published['prediction']
        spec=resolved(published['spec'])
        if model['algorithm']!=name or model['factors']!=FACTORS or spec['candidate_policy']!='frozen_momentum':
            raise ValueError('forward_model_or_pool_mismatch')
        latest=max(model['versions'],key=lambda v:v['cutoff']) if name!='IdentityHash' else None
        if latest:
            reader.file(latest['model'])
        members[name]=dict(source=ref,fit=latest,trained_at=model['trained_at'],spec=spec,
                           account=published['account']['contract'])
    common=members[METHODS[0]]['account']
    if any(m['account']!=common for m in members.values()):
        raise ValueError('different_shadow_contracts')
    return pins['historical'],members


def score_population(frame, members, reader):
    if frame.empty or frame.trade_date.nunique()!=1 or frame.security_id.duplicated().any() or frame.stock_code.duplicated().any():
        raise ValueError('invalid_shadow_universe')
    result=frame[KEYS].copy()
    for name in METHODS:
        member=members[name]
        spec=member['spec']
        if name=='IdentityHash':
            scores=control_scores(frame).reindex(frame.index).to_numpy()
        else:
            values,cols=transform_features(frame,spec['factors'],spec['feature_transform'],spec['mad_scale'],spec['missing_flags'])
            matrix=values[cols].to_numpy(np.float32)
            path=reader.file(member['fit']['model'])
            if name=='Ridge':
                with np.load(path,allow_pickle=False) as m:
                    scores=((np.where(np.isnan(matrix),m['median'],matrix)-m['center'])/m['scale'])@m['coef']+m['bias']
            else:
                import xgboost as xgb
                booster=xgb.Booster(model_file=path)
                booster.set_param({'nthread':4})
                scores=booster.inplace_predict(matrix)
        ranked=rank_candidates(frame.assign(xgb=scores),'xgb',contract(spec,spec['horizon']))
        result[name+'_score']=scores
        result[name+'_rank']=ranked['rank'].reindex(frame.index)
    return result


def future_sessions(calendar, stamp, version, count):
    # Register before the signal session opens. A model trained for Q4 is not rolled silently into Q1.
    return [dict(signal=str(a.date()),decision=str(b.date())) for a,b in zip(calendar[:-1],calendar[1:])
            if opening(a)>stamp and str(b.to_period('Q'))==version][:count]


def register_accounts(settings, ref, reader):
    check=reader.json(ref)
    if not check['ready'] or check['issues']:
        return None
    root=finance_root(settings)
    with exclusive_file_lock(root/'registration.lock'):
        path=root/'registration.json'
        if path.exists():
            return file_reference(settings,path)
        stamp=aware(actual_now())
        if (not aware(check['received_at'])<=aware(check['checked_at'])<=stamp
                or aware(check['checked_at'])>=aware(check['deadline'])):
            raise ValueError('invalid_readiness_clock')
        for field in ('candidate_rows','versions','disclosure_dates','cap_crosscheck','input_receipt'):
            reader.file(check[field])
        dep,_,cal=registered(settings,reader)
        historical,members=resources(reader)
        x=members['XGBoost']
        version=x['fit']['version']
        if members['Ridge']['fit']['version']!=version or any(aware(v['trained_at'])>=stamp for v in members.values()):
            raise ValueError('invalid_model_vintage')
        sessions=future_sessions(cal,stamp,version,x['account']['rebalance_interval'])
        if not sessions:
            return None
        bundle=root/'src'/uuid4().hex[:12]
        bundle.mkdir(parents=True,exist_ok=False)
        implementation=capture_source(bundle)
        cli=PROJECT_ROOT/'scripts/forward_selection.py'
        cli_copy=bundle/implementation['snapshot']/'scripts'/cli.name
        with cli_copy.open('xb') as f:
            f.write(cli.read_bytes())
        confirm_source(implementation)
        if sha256(cli_copy)!=sha256(cli):
            raise ValueError('forward_cli_changed')
        implementation['cli']=file_reference(settings,cli_copy)
        record=dict(kind='five_factor_shadow_registration_v1',registered_at=stamp.isoformat(),historical=historical,
                    momentum_deployment=dep,readiness=ref,methods=members,sessions=sessions,fit_quarter=version,
                    phases=list(range(x['account']['rebalance_interval'])),execution=x['account'],
                    primary='paired_daily_net_returns',block_lengths=[21,42],fees='fixed_at_registration',
                    execution_policy=execution_policy(),
                    implementation=save_json(settings,bundle,'source',implementation))
        json_new(path,record,before_publish=lambda:require_before(opening(sessions[0]['signal'])))
        return file_reference(settings,path)


def require_before(deadline):
    if aware(actual_now())>=deadline:
        raise MissedDecision('decision_passed_during_commit')


def emit_scores(settings, registration, ref, reader):
    check=reader.json(ref)
    plan=reader.json(registration)
    session=dict(signal=check['signal'],decision=check['decision'])
    if not check['ready'] or session not in plan['sessions']:
        return None
    deadline=opening(session['decision'])
    root=finance_root(settings)/'predictions'/session['signal']
    with exclusive_file_lock(root/'capture.lock'):
        end=root/'event.json'
        if end.exists():
            event=reader.json(file_reference(settings,end))
            if event['registration']!=registration or event['input']!=ref:
                raise ValueError('different_committed_shadow_input')
            reader.file(event['rankings'])
            return file_reference(settings,end)
        if aware(actual_now())>=deadline:
            return None
        if (aware(check['deadline'])!=deadline or aware(plan['registered_at'])>=opening(session['signal'])
                or not close_available(session['signal'])<=aware(check['received_at'])<=aware(check['checked_at'])<deadline
                or aware(check['checked_at'])>aware(actual_now())):
            raise ValueError('registration_or_input_after_deadline')
        with duckdb.connect() as con:
            frame=con.read_parquet(str(reader.file(check['candidate_rows']))).df()
        if len(frame)!=check['candidates'] or hashlib.sha256(key_bytes(frame)).hexdigest()!=check['candidate_keys_sha256']:
            raise ValueError('shadow_population_changed')
        # Record actual scorer bytes. Archive all candidates together so one model cannot publish alone.
        from .frozen_source import implementation_record
        code=implementation_record(SCORING_SOURCE)
        source=reader.json(plan['implementation'])
        frozen=source['files_sha256']
        scorer=score_population
        if any(frozen['src/quant_core/'+k]!=v for k,v in code['files_sha256'].items()):
            scorer=frozen_function(reader,plan['implementation'],'forward_selection_campaign','score_population')
            code=dict(implementation=plan['implementation'], git_commit=source['git_commit'],
                      files_sha256={k:frozen['src/quant_core/'+k] for k in SCORING_SOURCE})
        ranked=scorer(frame,plan['methods'],reader)
        out=root/uuid4().hex[:12]
        out.mkdir(exist_ok=False)
        event=dict(kind='five_factor_scores_v1',registration=registration,input=ref,session=session,
                   candidates=len(ranked),candidate_keys_sha256=check['candidate_keys_sha256'],
                   implementation=code,
                   rankings=save_frame(settings,out,'scores',ranked),generated_at=actual_now().isoformat())
        try:
            json_new(end,event,before_publish=lambda:require_before(deadline))
        except MissedDecision:
            save_json(settings,out,'late',event)
            return None
        return file_reference(settings,end)


def status(settings):
    reader=PublicationReader(settings)
    root=finance_root(settings)
    path=root/'registration.json'
    registration=file_reference(settings,path) if path.exists() else None
    plan=reader.json(registration) if registration else {}
    sessions={s['signal']:s['decision'] for s in plan.get('sessions',[])}
    readiness=plan.get('readiness')
    readiness_day=reader.json(readiness)['signal'] if readiness else None
    signals=set(sessions)
    signals.update(p.name for p in (root/'inputs').glob('????-??-??') if p.is_dir())
    if readiness_day:
        signals.add(readiness_day)
    now=aware(actual_now())
    counts=dict(pending=0, source_gap=0, inputs_ready=0, on_time=0, missing=0)
    days=[]
    for day in sorted(signals):
        if day in sessions:
            scope='registered'
        elif day==readiness_day:
            scope='readiness'
        else:
            scope='input_only'
        ref=readiness if scope=='readiness' else latest_review(settings,day)
        evidence=reader.json(ref) if ref else {}
        attempt=None
        if not evidence:
            failed=max((root/'inputs'/day).glob('*/failure.json'),key=lambda p:p.stat().st_mtime_ns,default=None)
            if failed:
                attempt=file_reference(settings,failed)
                partial=reader.json(attempt)
                evidence=dict(decision=partial['decision'],ready=False,
                              issues=['financial_receipts_incomplete',*partial['failed_requests']])
        event=root/'predictions'/day/'event.json'
        recorded=file_reference(settings,event) if event.exists() else None
        decision=sessions.get(day, evidence.get('decision'))
        if evidence and (evidence.get('signal',day)!=day or evidence['decision']!=decision):
            raise ValueError('shadow_input_session_mismatch')
        state='pending'
        if evidence:
            state='inputs_ready' if evidence.get('ready') else 'source_gap'
        if recorded:
            entry=reader.json(recorded)
            if (scope!='registered' or entry['session']!=dict(signal=day,decision=decision)
                    or entry['registration']!=registration or entry['input']!=ref):
                raise ValueError('shadow_event_binding_mismatch')
            reader.file(entry['rankings'])
            state='on_time'
        elif scope=='registered' and now>=opening(decision):
            state='missing'
        if scope=='registered':
            counts[state]+=1
        days.append(dict(signal=day,decision=decision,scope=scope,state=state,review=ref,attempt=attempt,counts=evidence.get('counts'),
                         ready=evidence.get('ready'),issues=evidence.get('issues'),event=recorded))
    return dict(registration=registration,expected=len(sessions),counts=counts,days=days,shadow=account_status(settings))


def _run_due(settings):
    reader=PublicationReader(settings)
    path=finance_root(settings)/'registration.json'
    registration=file_reference(settings,path) if path.exists() else None
    for receipt in receive_due(settings):
        capture=reader.json(receipt)
        ref=latest_review(settings,capture['signal'])
        if ref is None or (not reader.json(ref)['ready'] and aware(actual_now())<aware(capture['deadline'])):
            ref=review_inputs(settings,receipt)
        if registration is None:
            registration=register_accounts(settings,ref,reader)
        if registration:
            emit_scores(settings,registration,ref,reader)


def run_due(settings):
    try:
        # 风控退出和旧仓估值单独推进，即使新财务数据未到也可照常工作。
        try:
            process_shadow(settings,prepare_entries=False)
        finally:
            try:
                _run_due(settings)
            finally:
                process_shadow(settings)
        return status(settings)
    except Exception as error:
        now=aware(actual_now())
        folder=finance_root(settings)/'failures'
        folder.mkdir(parents=True,exist_ok=True)
        reason=getattr(error,'category',None) or type(error).__name__
        if isinstance(error,ValueError) and str(error).isascii() and str(error).replace('_','').isalnum():
            reason=str(error)
        json_new(folder/(uuid4().hex+'.json'),dict(at=now.isoformat(),reason=reason))
        raise


def verify_scorers(settings):
    reader=PublicationReader(settings)
    _,members=resources(reader)
    data=LabInputs(settings,source_pins())
    month=max(data.marts)
    sample=data.monthly(month,members['XGBoost']['spec'])
    ref=reader.json(members['XGBoost']['source'])['results'][0]['prediction']['parts'][month]
    with duckdb.connect() as con:
        day=con.read_parquet([str(reader.file(p)) for p in ref]).aggregate('max(trade_date)').fetchall()[0][0]
    frame=sample.loc[sample.trade_date.eq(day)].sort_values(KEYS).reset_index(drop=True)
    got=score_population(frame,members,reader).set_index(KEYS)
    with duckdb.connect() as con:
        for name,member in members.items():
            parts=reader.json(member['source'])['results'][0]['prediction']['parts'][month]
            truth=con.read_parquet([str(reader.file(p)) for p in parts]).df()
            truth=truth.loc[truth.trade_date.eq(day)].set_index(KEYS).sort_index()
            aligned=got.sort_index()
            if not aligned.index.equals(truth.index):
                raise ValueError('forward_scorer_replay_keys_differ')
            np.testing.assert_array_equal(aligned[name+'_score'],truth.score)
            np.testing.assert_array_equal(aligned[name+'_rank'],truth['rank'])
    return dict(signal=str(day.date()),candidates=len(frame),methods=METHODS)
