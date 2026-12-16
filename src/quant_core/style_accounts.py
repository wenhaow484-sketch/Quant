"""精确重用固定实验。缺少历史规模或行业用途时逐组记阻断原因。"""
from hashlib import sha256 as digest
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_indicator_study import frozen_month
from .experiment_plan import ModelSpec
from .experiment_runner import key_bytes
from .experiment_samples import KEYS, named_matrix
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .published_experiments import research_sources
from .style_finance import FOUR, FROZEN, NAMESPACE, PROTOCOL
from .style_panel import FEATURES, MOM, PINS, save


def check_matrices(con,study,reader,panel,models):
    import xgboost as xgb
    fitted,hashes={},{}
    count={k:0 for k in models}
    train_n=0
    for k,record in models.items():
        model=xgb.Booster()
        model.load_model(str(reader.file(record['outputs']['model.ubj'])))
        if model.feature_names!=record['feature_names'] or model.num_boosted_rounds()!=120:
            raise ValueError('wrong feature order or number of boosting rounds')
        model.set_param({'nthread':3})
        fitted[k]=model
        hashes[k]=digest()
    for month,ref in panel['months'].items():
        path=str(reader.file(reader.json(ref)['outputs']['model_features']))
        frame=frozen_month(con,study,study.calendar,study.marts[month],study.extras[month],path,list(FOUR))
        stored=con.read_parquet(path).project(','.join(MOM)).df()
        if not np.array_equal(frame[list(MOM)].to_numpy(),stored.to_numpy(),equal_nan=True):
            raise ValueError('frozen momentum values or order changed')
        frame=frame.rename(columns=FOUR)
        train=frame.loc[frame.stage.eq('train') & frame.sample_reason.eq('supervised')]
        predict=frame.loc[frame.scorable & frame.stage.isin(('validation','diagnostic'))]
        key=key_bytes(train) if len(train) else None
        train_n+=len(train)
        for k,record in models.items():
            spec=ModelSpec(record['model_name'],tuple(record['feature_names']))
            if key is not None:
                x,y=named_matrix(train,spec,study.plan.label['name'])
                for part in (key,np.ascontiguousarray(x).tobytes(),y.tobytes()):
                    hashes[k].update(part)
            if len(predict):
                src=record['outputs']['predictions_'+month+'.parquet']
                saved=con.read_parquet(str(reader.file(src))).df()
                scores=fitted[k].inplace_predict(named_matrix(predict,spec)[0])
                if (not saved[KEYS].reset_index(drop=True).equals(predict[KEYS].reset_index(drop=True)) or
                        not np.array_equal(scores,saved.score.to_numpy())):
                    raise ValueError('published scores or prediction order changed')
                count[k]+=len(scores)
    checks={}
    for k,record in models.items():
        if (hashes[k].hexdigest()!=record['training_matrix_sha256'] or train_n!=record['sample_counts']['train']['supervised']
                or count[k]!=record['prediction_rows']):
            raise ValueError('frozen supervised rows, matrix or prediction count mismatch')
        checks[k]=dict(training_rows=train_n,training_matrix_sha256=hashes[k].hexdigest(),predictions=count[k],
                       rounds=120,features=record['feature_names'],model_sha256=record['model_sha256'])
    return checks


def holding_exposure(con,reader,model,cell,out):
    def view(key):
        con.read_parquet(str(reader.file(model['outputs'][key+'.parquet']))).create_view(key,replace=True)
    for key in ('holdings','nav','trade_attribution'):
        view(key)
    initial=model['backtest_contract']['initial_cash']
    end=con.execute("""WITH n AS (SELECT phase,arg_max(equity,date) equity FROM nav GROUP BY phase),
        l AS (SELECT phase,sum(net_pnl) pnl FROM trade_attribution GROUP BY phase)
        SELECT count(*),max(abs(equity-?-pnl)) FROM n JOIN l USING(phase)""",[initial]).fetchall()[0]
    discrepancy=con.execute("""WITH h AS (SELECT phase,date,sum(value) v FROM holdings GROUP BY ALL)
        SELECT max(abs(n.equity-n.cash-coalesce(v,0))) FROM nav n LEFT JOIN h USING(phase,date)""").fetchall()[0][0]
    lots=con.execute("""SELECT max(abs(gross_pnl-cost-net_pnl)) FROM trade_attribution""").fetchall()[0][0]
    if end[0]!=21 or max(end[1],discrepancy,lots)>1e-5:
        raise ValueError('lot, last equity or daily holding marks fail reconciliation')
    # 以净值为权重分母。现金/未知权重独列；只对已知持仓归一化。
    terms=','.join(f"""sum(h.value) FILTER(WHERE s.{f} IS NOT NULL) AS w_{f},
        sum(h.value*s.{f}) FILTER(WHERE s.{f} IS NOT NULL) AS sx_{f}""" for f in FEATURES)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE held AS SELECT h.phase,h.date,{terms}
        FROM holdings h LEFT JOIN exposure s ON h.security_id=s.security_id AND h.stock_code=s.stock_code
        AND h.date=s.trade_date GROUP BY h.phase,h.date""")
    tables=[]
    for f in FEATURES:
        tables.append(f"""SELECT '{cell}' model,'{f}' feature,n.date,n.phase,n.cash/n.equity AS cash_weight,
            coalesce(w_{f},0)/n.equity known_weight,(n.equity-n.cash-coalesce(w_{f},0))/n.equity unknown_weight,
            (n.equity-n.cash)/n.equity industry_unknown_weight,sx_{f}/nullif(w_{f},0) holding_conditional,
            b.{f} candidate_mean,sx_{f}/nullif(w_{f},0)-b.{f} deviation_from_candidate_mean
            FROM nav n LEFT JOIN held USING(phase,date) LEFT JOIN candidate b ON b.trade_date=n.date""")
    save(con,' UNION ALL '.join(tables),out/(cell+'_exposure.parquet'))
    return dict(phases=end[0],terminal_max_error=end[1],nav_max_error=discrepancy,lot_max_error=lots)


def compare(settings):
    pins=read(PINS)
    reg=read(FROZEN)
    study=DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison'])
    r=study.reader
    panel=r.json(pins['panel'])
    deps=dict(panel=pins['panel'],old_models=reg['models'],old_comparison=reg['comparison'],
              protocol=sha256(PROTOCOL),implementation=sha256(Path(__file__)),calendar=study.clock['calendar_sha256'])
    root=settings.reports/NAMESPACE/'accounts'/fingerprint(deps)
    def produce(out):
        old=r.json(reg['models'])
        comp=r.json(reg['comparison'])
        release={}
        for group,k in [('R0','A'),('R1','B_250')]:
            receipt=r.json(old['cells'][k])
            record=r.json(receipt['experiment'])
            if (receipt['saved_model_predictions_checked']!=record['prediction_rows'] or
                    (group=='R0' and not receipt['exact_original_a']) or record['status']!='complete'):
                raise ValueError('prior model exactness evidence missing')
            for ref in record['outputs'].values():
                r.file(ref)
            release[group]=record
        if (release['R0']['sample_hashes']!=release['R1']['sample_hashes'] or
                release['R0']['backtest_contract']!=release['R1']['backtest_contract']):
            raise ValueError('different original pool, order or account')
        changes={k:v for k,v in panel['statistics'].items() if k.startswith('changes_') and v}
        if changes:
            raise ValueError('corrected R1 required before incremental comparison')
        parts=[r.json(ref)['outputs'] for ref in panel['months'].values()]
        files={}
        with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.read_parquet([str(r.file(v['parameters'])) for v in parts]).create_view('params')
            maxima=con.execute('SELECT '+','.join('max(n_'+f+') AS '+f for f in ('size','bp','ep'))+' FROM params').df().iloc[0].to_dict()
            if max(maxima.values())>=read(PROTOCOL)['standardization']['min_n']:
                raise ValueError('market admission changed; review registered conditional cells')
            checks=check_matrices(con,study,r,panel,release)
            con.read_parquet([str(r.file(v['style_exposures'])) for v in parts]).create_view('exposure')
            con.execute('CREATE TEMP TABLE candidate AS SELECT trade_date,'+
                        ','.join('avg('+f+') AS '+f for f in FEATURES)+' FROM exposure GROUP BY trade_date')
            for group,record in release.items():
                checks[group]['accounts']=holding_exposure(con,r,record,group,out)
                files[group+'_exposure']=out/(group+'_exposure.parquet')
            # 这两组已存在全部21相位及逐日配对；引用原收盘估值和原成交费用。
            for name in ('accounts','account_intervals','account_differences','models','paired_days'):
                path=out/(name+'.parquet')
                src=str(r.file(comp['outputs'][name]))
                col='comparison' if name in ('paired_days','account_differences') else 'model'
                filter_="comparison='B_250-A'" if col=='comparison' else "model IN ('A','B_250')"
                con.read_parquet(src).create_view('old_result',replace=True)
                label="'R1-R0'" if col=='comparison' else "CASE model WHEN 'A' THEN 'R0' ELSE 'R1' END"
                save(con,f'SELECT * REPLACE({label} AS {col}) FROM old_result WHERE {filter_}',path)
                files[name]=path
        status=dict(R0='exact_replay_of_saved_model',R1='exact_replay_of_saved_model',
                    R1_corrected='not_required_no_value_or_mask_changes',
                    R2='not_run_no_broad_dated_A_shares',R3='not_run_size_and_ordinary_value_scope',
                    R4='not_run_size_and_ordinary_value_scope',R4_mask='not_run_market_availability_not_established')
        policy=read(PROTOCOL)
        rep=out/'status.json'
        json_new(rep,dict(groups=status,checks=checks,max_market_pool={k:int(v) for k,v in maxima.items()},
                 calendar=study.clock,industry='not_run_missing_historical_version_and_availability',
                 comparisons={k:('exact_paired' if k=='R1-R0' else 'not_run') for k in policy['comparisons']},
                 stress_cost='not_registered',benchmark='equal_weight_valid_frozen_candidates',new_training=0))
        files['status']=rep
        return files,dict(reused=2,new_training=0,phases_per_model=21)
    with exclusive_file_lock(settings.state/'style-accounts-v1.lock'):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
