"""Explicit worker entry. A job publishes one manifest after all variants and reconciliations succeed."""
from functools import partial
import os
import platform
import time
from importlib.metadata import version

from .config import within_root
from .lab_account import account_run
from .lab_data import LabInputs, frozen_scores,save_json
from .lab_spec import variants, resolved
from .lab_store import LabStore, digest, now
from .lab_tasks import JobCancelled, append_log, log_failure, report_progress
from .lab_implementation import capture_source, confirm_source
from .ml_finance_panel import FEATURE_NAMES

MODEL_KEYS=('algorithm','schedule','horizon','factors','train','validation','evaluation','end')


def training_key(p):
    p=resolved(p)
    fields=list(MODEL_KEYS)
    fields+=['feature_transform','mad_scale','missing_flags','target_transform']
    if p['candidate_policy']!='frozen_momentum':
        fields.append('candidate_policy')
    if any(f in FEATURE_NAMES for f in p['factors']):
        fields.append('release')
    fields += ['alpha'] if p['algorithm']=='Ridge' else ['depth','learning_rate','rounds']
    if p['algorithm']=='LightGBM':
        fields.append('leaves')
    return digest({k:p[k] for k in fields})


def run_job(settings,key):
    store=LabStore(settings)
    with store.connection(True) as con:
        if con.execute("UPDATE lab_runs SET state='running',pid=? WHERE id=? AND state='queued'",(os.getpid(),key)).rowcount!=1:
            return
    started=time.perf_counter()
    progress=partial(report_progress,store,key)
    append_log(store,key,'STARTED')
    try:
        row=store.get(key)
        spec=row['spec']
        cases=variants(spec)
        progress('核验已登记的输入与交易日历')
        data=LabInputs(settings,row['pins'])
        folder=within_root(store.output,key)
        folder.mkdir(parents=True,exist_ok=False)
        impl=capture_source(folder)
        results=[]
        models={}
        if spec['mode']=='diagnose':
            from .lab_diagnostics import diagnose
            results=[diagnose(data,cases[0],folder,progress)]
        elif spec['mode'] in ('prepare','coverage'):
            from .lab_training import prepare
            results=prepare(data,spec,progress)
        else:
            for number,p in enumerate(cases):
                out=folder/str(number)
                out.mkdir()
                if p['mode']=='train':
                    from .lab_training import train
                    signature=training_key(p)
                    if signature not in models:
                        models[signature]=train(data,p,out,progress)
                    model=models[signature]
                elif p['source'].startswith('local/'):
                    _,old,idx=p['source'].split('/')
                    record=store.result(old)
                    model=record['results'][int(idx)]['prediction']
                    if record['sources']['price']!=row['pins']['price']:
                        raise ValueError('预测和回测的候选来源不同')
                else:
                    model=frozen_scores(data,p['source'])|{'frozen_cell':p['source']}
                account=account_run(data,p,model,out,progress)
                results.append(dict(spec=p,prediction=model,account=account))
        registered=row['pins'].get('factor_mining',{}).get('release')
        verified=store.input_pins(spec,mining_release=registered) if registered else store.input_pins(spec)
        if verified!=row['pins']:
            raise ValueError('运行期间输入发布发生变化')
        confirm_source(impl)
        for used in tuple(data.reader.inputs.values()):
            data.reader.file(used,data_root=used['root']=='data_root')
        manifest=dict(schema=1,id=key,spec=spec,sources=row['pins'],clock=data.clock,results=results,
            implementation=impl,
            environment={k:version(k) for k in ('pandas','numpy','duckdb','scikit-learn','lightgbm','xgboost')},
            python=platform.python_version(),created=now(),elapsed_seconds=time.perf_counter()-started,research_ready=False)
        if data.prepared:
            manifest['window_index']=save_json(settings,folder,'windows',list(data.prepared.values()))
        progress('核验完成，发布结果')
        store.publish(key,manifest)
        append_log(store,key,f'COMPLETE elapsed_seconds={time.perf_counter()-started:.3f}')
    except JobCancelled:
        store.set_state(key,'cancelled','已取消；未发布部分输出')
        append_log(store,key,'CANCELLED')
    except Exception as exc:
        store.set_state(key,'failed',str(exc)[:440] or type(exc).__name__)
        log_failure(store,key,exc)
        raise
