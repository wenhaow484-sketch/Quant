"""Explicit worker entry. A job publishes one manifest after all variants and reconciliations succeed."""
from functools import partial
import os
from pathlib import Path
import platform
from importlib.metadata import version

from .config import within_root
from .frozen_source import implementation_record
from .lab_account import account_run
from .lab_data import LabInputs, frozen_scores,save_json
from .lab_spec import variants
from .lab_store import LabStore, digest, now, source_pins
from .lake import sha256
from .ml_finance_panel import FEATURE_NAMES

MODEL_KEYS=('algorithm','schedule','horizon','factors','train','validation','evaluation','end')


def training_key(p):
    fields=list(MODEL_KEYS)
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
    progress=partial(store.set_state,key,'running',pid=os.getpid())
    try:
        row=store.get(key)
        spec=row['spec']
        cases=variants(spec)
        progress('核验已登记的输入与交易日历')
        data=LabInputs(settings,row['pins'])
        folder=within_root(store.output,key)
        folder.mkdir(parents=True,exist_ok=False)
        impl_files={p.name for p in Path(__file__).parent.glob('lab_*.py')} | {
            'cross_month.py','open_returns.py','ml_mart.py','return_identity.py','top4_portfolio.py','top4_ranking.py',
            'top4_attribution.py','contract_replay.py','replay_inputs.py','backtest_contract.py','csmar_diagnostic_inputs.py',
            'target_recovery_panel.py','ml_finance_data.py','annual_recovery_verify.py','experiment_samples.py'}
        impl=implementation_record(impl_files)
        snapshot=folder/'implementation'
        snapshot.mkdir()
        code_root=Path(__file__).parent
        for name,expected in impl['files_sha256'].items():
            saved=snapshot/name
            with saved.open('xb') as target:
                target.write((code_root/name).read_bytes())
            if sha256(saved)!=expected:
                raise ValueError('计算实现与登记时的摘要不一致')
        impl['snapshot']='implementation'
        results=[]
        models={}
        if spec['mode'] in ('prepare','coverage'):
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
        if source_pins()!=row['pins']:
            raise ValueError('运行期间输入发布发生变化')
        if any(sha256(code_root/name)!=expected for name,expected in impl['files_sha256'].items()):
            raise ValueError('运行期间研究实现发生变化，请复制配置重试')
        for used in tuple(data.reader.inputs.values()):
            data.reader.file(used,data_root=used['root']=='data_root')
        manifest=dict(schema=1,id=key,spec=spec,sources=row['pins'],clock=data.clock,results=results,
            implementation=impl,
            environment={k:version(k) for k in ('pandas','numpy','duckdb','scikit-learn','lightgbm','xgboost')},
            python=platform.python_version(),created=now(),research_ready=False)
        if data.prepared:
            manifest['window_index']=save_json(settings,folder,'windows',list(data.prepared.values()))
        store.publish(key,manifest)
    except Exception as exc:
        store.set_state(key,'failed',str(exc)[:440] or type(exc).__name__)
        raise
