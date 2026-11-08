"""仅在双年龄面板完成逐键验收后重放原静态训练、预测和连续账户。"""
from pathlib import Path
import tempfile

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .csmar_age_panel import NAMESPACE,registration
from .csmar_age_quality import checked
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_financial import read
from .experiment_inputs import ExperimentInputs,require_registered
from .experiment_plan import BASE_FEATURES,ModelSpec
from .experiment_runner import IMPLEMENTATION_FILES,baseline_design_matches,read_month,run_one
from .experiment_samples import KEYS,named_matrix
from .frozen_source import verify_frozen_source
from .history_runner import history_catalog
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference


class AgeInputs(ExperimentInputs):
    """仅以已核对摘要的规范化交易日向量接续两份缺档的原始文件。"""
    def __init__(self,settings,registered):
        meta=registered['dependencies']
        d=DiagnosticInputs(settings,meta['study'])
        self.settings,self.plan,self.reader=settings,d.plan,d.reader
        plan,reader=self.plan,self.reader
        self.clock,self.calendar=d.clock,d.calendar
        self.history=reader.json(plan.inputs['acceptance'])|{'_acceptance_ref':plan.inputs['acceptance']}
        self.baseline=reader.json(plan.inputs['baseline'])
        self.review=reader.json(plan.inputs['legacy_review'])
        self.comparison=reader.json(plan.inputs['corrected_comparison'])
        self.original=reader.json(meta['m0'])
        self.month_refs,self.periods=d.marts,sorted(d.marts)
        self.selected_periods=self.periods
        self.months,self.mart_paths={},{}
        self.parts={m:v[1] for m,v in d.extras.items()}
        self.data_days=pd.DatetimeIndex([r['trade_date'] for m in self.periods for r in self.history['monthly'][m]['daily_coverage']])
        if (self.baseline.get('kind')!='xgb_open20_baseline_v1' or self.baseline['research_ready'] is not False
            or self.review['source']!=plan.inputs['baseline'] or self.review['acceptance']!=plan.inputs['acceptance']
            or self.review['partitions']!=self.baseline['partitions'] or self.comparison['review']!=plan.inputs['legacy_review']
            or self.comparison['configuration']['groups']['C']!=plan.backtest.record()
            or require_registered(settings,plan)!=meta['original_registration'] or self.original['model_name']!='M0'
            or self.original['feature_audit']!=d.sources['feature_audit'] or plan.training['baseline_check']!='required_exact'
            or not baseline_design_matches(self) or tuple(plan.phases)!=tuple(range(21)) or plan.training['rounds']!=120):
            raise ValueError('冻结样本、C交易契约或精确复现条件不符')
        self.provenance=verify_frozen_source(self.baseline,mode='recalculate')
        # 缺失只允许出现在已验证日历的两类历史来源。任何其他缺档或哈希变化均失败。
        absent={(v[k],v[h]) for v in d.clock['unavailable_legacy_sources']
                for k,h in [('path','sha256'),('manifest','manifest_sha256')]}
        found=set()
        for ref in self.original['protection']['inputs']:
            try:
                reader.file(ref,data_root=ref.get('root')=='data_root')
            except FileNotFoundError:
                key=(ref['path'],ref['sha256'])
                if ref.get('root')!='data_root' or key not in absent:
                    raise
                found.add(key)
        if found!=absent:
            raise ValueError('声明缺档与冻结保护清单不符')
        for ref in self.original['outputs'].values():
            reader.file(ref)
        directory=Path(plan.inputs['baseline']['path']).parent
        def original(name,key):
            return reader.file(dict(path=(directory/name).as_posix(),sha256=self.baseline[key]))
        self.original_model=original('model.ubj','model_sha256')
        self.original_daily=original('daily_metrics.parquet','daily_metrics_sha256')
        self.original_coverage=original('daily_coverage.parquet','daily_coverage_sha256')
        ledger=history_catalog(settings,reader.json(self.history['history_plan']))
        self.ledger_before={p:sha256(p) for p in (settings.state/'api_control.duckdb',ledger) if p.is_file()}


def attach(frame,finance,cols,*,flags):
    checks=['stage','feature_available_at','earliest_decision_at']
    joined=frame.merge(finance,on=KEYS,how='left',sort=False,validate='one_to_one',indicator=True,suffixes=('','_finance'))
    if (len(frame)!=len(finance) or not joined.pop('_merge').eq('both').all()
        or not joined[KEYS].reset_index(drop=True).equals(frame[KEYS].reset_index(drop=True))
        or not joined.scorable.eq(joined.price_volume_valid).all()):
        raise ValueError('金融面板改变原预测集合或顺序')
    for k in checks:
        a,b=joined[k],joined.pop(k+'_finance')
        if not ((a==b)|(a.isna()&b.isna())).all():
            raise ValueError('原决策时点及阶段不同 '+k)
    if flags:
        for c in cols:
            flag=c+'_available'
            v=joined[c].notna().astype('uint8')
            if flag in joined and not v.eq(joined[flag]).all():
                raise ValueError('面板可用性标志错误')
            joined[flag]=v
    return joined


def adapter(cell,paths,cols):
    if cell=='A':
        return read_month
    flags=cell.startswith('C')
    def load(con,bundle,m,part):
        frame=read_month(con,bundle,m,part)
        keys=KEYS+['feature_available_at','earliest_decision_at','stage','price_volume_valid']
        fields=cols+[c+'_available' for c in cols if flags and cell.endswith('250')]
        finance=con.read_parquet(paths[m]).project(','.join(keys+fields)).df()
        return attach(frame,finance,cols,flags=flags)
    return load


def exact_a(con,reader,new,old):
    for k in ('model_sha256','training_matrix_sha256','sample_counts','sample_hashes','prediction_rows','backtest_dates'):
        if new[k]!=old[k]:
            raise ValueError('A未精确复现 '+k)
    if set(new['outputs'])!=set(old['outputs']):
        raise ValueError('A输出项变化')
    for name,ref in old['outputs'].items():
        if not name.endswith('.parquet'):
            continue
        a=str(reader.file(ref))
        b=str(reader.file(new['outputs'][name]))
        if con.execute("""SELECT EXISTS ((FROM read_parquet(?) EXCEPT ALL FROM read_parquet(?))
                        UNION ALL (FROM read_parquet(?) EXCEPT ALL FROM read_parquet(?)))""",[a,b,b,a]).fetchone()[0]:
            raise ValueError('A的逐行预测、排名或账户不一致 '+name)
    for k in ('m0_original_model_scores_evaluation_exact','m0_corrected_c_financial_match'):
        if new['validation'][k] is not True:
            raise ValueError('A缺少原始精确验收')


def reload_scores(con,bundle,spec,loader,report):
    import xgboost as xgb
    model=xgb.Booster()
    model.load_model(str(bundle.reader.file(report['outputs']['model.ubj'])))
    if model.feature_names!=list(spec.feature_names):
        raise ValueError('重新加载的模型特征顺序不符')
    n=0
    for name,ref in report['outputs'].items():
        if not name.startswith('predictions_'):
            continue
        m=name[len('predictions_'):-len('.parquet')]
        f=loader(con,bundle,m,bundle.parts[m])
        f=f.loc[f.scorable & f.stage.isin(('validation','diagnostic'))]
        saved=con.read_parquet(str(bundle.reader.file(ref))).df()
        if (not saved[KEYS].reset_index(drop=True).equals(f[KEYS].reset_index(drop=True)) or
            not np.array_equal(saved.score.to_numpy(),model.inplace_predict(named_matrix(f,spec)[0]))):
            raise ValueError('加载模型后的完整预测不符 '+m)
        n+=len(f)
    if n!=report['prediction_rows'] or n==0:
        raise ValueError('模型加载验证行数不符')
    return n


def model_context(settings):
    reader,cfg,qpath,quality,old,new,masks=checked(settings)
    reg,_,_=registration(settings)
    deps=dict(quality=file_reference(settings,qpath),registration=file_reference(settings,reg),
              adapter=sha256(Path(__file__)),engine={f:sha256(Path(__file__).with_name(f)) for f in IMPLEMENTATION_FILES})
    root=settings.warehouse/'models'/NAMESPACE/fingerprint(deps)
    return reader,cfg,root,deps,old,new,masks


def run(settings,*,peak_memory=lambda:None):
    reader,cfg,root,deps,old,new,_=model_context(settings)
    root.mkdir(parents=True,exist_ok=True)
    with exclusive_file_lock(root/'run.lock'):
        bundle=AgeInputs(settings,reader.json(deps['registration']))
        cols=[s.split('.')[-1] for s in cfg['indicators']]
        cells={}
        parent=None
        for cell in cfg['models']:
            numeric=cell.startswith('B')
            features=tuple(BASE_FEATURES)+tuple(c if numeric else c+'_available' for c in cols if cell!='A')
            spec=ModelSpec('M0' if cell=='A' else cell,features)
            loader=adapter(cell,new if cell.endswith('250') else old,cols)
            record=root/(cell+'.json')
            expected=dict(dependencies=deps,cell=cell,features=list(features),parent=parent['_reference'] if parent else None)
            if record.exists():
                receipt=reader.json(file_reference(settings,record))
                if receipt['descriptor']!=expected:
                    raise ValueError('不一致的模型断点')
                ref=receipt['experiment']
                report=reader.json(ref)
                for v in report['outputs'].values():
                    reader.file(v)
            else:
                folder=Path(tempfile.mkdtemp(prefix=cell+'-',dir=root))
                print('running',cell,flush=True)
                def progress(value):
                    for key in ('training_month','prediction_month'):
                        if key in value and value[key][-2:] in ('01','07'):
                            print(cell,key,value[key],flush=True)
                ref=run_one(bundle,spec,deps['registration'],deps['quality'],bundle.parts,parent=parent,
                            month_reader=loader,output_directory=folder,output_kind='csmar_four_age_static_cell_v1',
                            peak_memory=peak_memory,progress=progress)
                report=reader.json(ref)
                with duckdb.connect(config={'threads':4}) as con:
                    con.execute("SET TimeZone='Asia/Shanghai'")
                    if cell=='A':
                        exact_a(con,reader,report,bundle.original)
                    n=reload_scores(con,bundle,spec,loader,report)
                json_new(record,dict(descriptor=expected,experiment=ref,saved_model_predictions_checked=n,
                                     exact_original_a=cell=='A',equivalent_calendar=bundle.clock))
            if (report['status']!='complete' or report['registration']!=deps['registration']
                or report['feature_audit']!=deps['quality'] or report['feature_names']!=list(features)
                or report['model_name']!=spec.name or not report['validation']['repeat_predictions_exact']):
                raise ValueError('模型、财务验收或输入特征冲突')
            cells[cell]=file_reference(settings,record)
            if cell=='A':
                parent=report|{'_reference':ref}
            print('verified',cell,flush=True)
        result=root/'manifest.json'
        content=dict(kind='csmar_four_age_models_v1',dependencies=deps,cells=cells,status='complete')
        if result.exists():
            if read(result)!=content:
                raise ValueError('模型发布冲突')
        else:
            json_new(result,content)
        return result
