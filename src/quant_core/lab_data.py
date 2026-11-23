"""Explicit monthly input and prediction references for workbench experiments."""
import re

import duckdb
import numpy as np
import pandas as pd

from .csmar_diagnostic_inputs import DiagnosticInputs
from .experiment_samples import KEYS
from .lab_store import source_pins
from .lake import json_new, parquet_new
from .market_month import file_reference
from .ml_finance_data import load_month as finance_month
from .ml_finance_panel import FEATURE_NAMES
from .target_recovery_panel import load_month as recovery_month


class LabInputs(DiagnosticInputs):
    def __init__(self,settings,pins):
        selected = pins.get('market_formulas', {}).get('factors', {})
        if {k:v for k,v in pins.items() if k!='factor_mining'}!=source_pins(selected):
            raise ValueError('登记的输入版本已变化，请从原配置复制新实验')
        super().__init__(settings,pins['price']['price_volume_v1']['comparison'])
        self.settings=settings
        self.pins=pins
        self.history=self.reader.json(self.plan.inputs['acceptance'])|{'_acceptance_ref':self.plan.inputs['acceptance']}
        self.baseline=self.reader.json(self.plan.inputs['baseline'])
        self.comparison=self.reader.json(self.plan.inputs['corrected_comparison'])
        self.sessions=self.calendar[self.calendar.strftime('%Y-%m').isin(self.marts)]
        self.prepared={}
        self.components=None
        self.formula_jobs = {}
        self.mining = {}
        if 'factor_mining' in pins:
            from .factor_mining import release
            pin = pins['factor_mining']
            _,self.mining = release(settings,pin['release'])
            if (not pin['factors'] or not set(pin['factors'])<=set(self.mining['admitted'])
                    or self.reader.json(self.mining['protocol']['market'])['sources']['frozen']!=self.plan.inputs['acceptance']):
                raise ValueError('单因子准入或行情来源与训练登记不同')
        if selected:
            from .lab_market_formulas import published_jobs
            self.formula_market, self.formula_jobs = published_jobs(self.reader, pins['market_formulas'], self.plan.inputs['acceptance'])

    def month_path(self,month):
        return self.reader.file(self.reader.json(self.marts[month])['partition'])

    def dates(self,a,b):
        if a> b or a[:7]<min(self.marts) or b[:7]>max(self.marts):
            raise ValueError('日期超出冻结数据范围')
        dates=self.sessions[(self.sessions>=a)&(self.sessions<=b)]
        if dates.empty:
            raise ValueError('区间内没有交易日')
        return dates

    def monthly(self,month,p,*,include_entry_pool=False):
        h=p['horizon']
        custom=[int(f[4:]) for f in p['factors'] if f.startswith('mom_') and int(f[4:]) not in (5,10,20)]
        base=['entry_candidate','features_valid','feature_available_at','earliest_decision_at']
        base+=list(set(p['factors']) & {'mom_5','mom_10','mom_20'})
        labels=[f'label_open_post_{h}',f'label_open_post_available_at_{h}',f'label_open_post_valid_{h}']
        with duckdb.connect() as con:
            frame=con.read_parquet(str(self.month_path(month))).project(','.join(KEYS+base+(labels if h in (5,10,20) else []))).df()
            extra=[f for f in p['factors'] if f in ('realized_vol_20','amount_ratio_5_20')]
            if extra:
                part=self.extras[month][1]
                df=con.read_parquet(str(self.reader.file(part['partition']))).project(','.join(KEYS+extra+['feature_available_at'])).df()
                frame=join(frame,df,clocks=('feature_available_at',))
            for name in p['factors']:
                if name in self.formula_jobs:
                    from .lab_market_formulas import monthly_values
                    job, lookback = self.formula_jobs[name]
                    values = monthly_values(self.reader, con, self.formula_market, job, lookback, month,
                                            self.reader.json(self.marts[month]), name)
                    frame = join(frame, values)
                    if not frame.pop('formula_candidate').eq(frame.entry_candidate).all():
                        raise ValueError('公式与原始训练样本的入池资格不一致')
            mined = [k for k in p['factors'] if k.startswith('mine_')]
            if mined:
                if not set(mined)<=set(self.pins.get('factor_mining',{}).get('factors',[])):
                    raise ValueError('训练登记缺少单因子发布')
                part = self.mining['panels'][month]
                values = con.read_parquet(str(self.reader.file(part))).select(*KEYS,'entry_candidate',*mined).df()
                frame = join(frame,values.rename(columns={'entry_candidate':'mining_candidate'}))
                if not frame.pop('mining_candidate').eq(frame.entry_candidate).all():
                    raise ValueError('单因子候选与训练 Mart 不同')
            mining_label = bool(mined and h not in (5,10,20) and h in self.mining['protocol']['horizons'])
            if mining_label:
                label_data = con.read_parquet(str(self.reader.file(self.mining['labels'][month]))).select(*KEYS,*labels).df()
                frame = join(frame,label_data)
            if custom or (h not in (5,10,20) and not mining_label):
                from .lab_windows import prepare_month
                ref=prepare_month(self,month,h,custom)
                out=con.read_parquet(str(self.reader.file(ref['data']))).project(','.join(KEYS+[f'mom_{v}' for v in custom]+(labels if h not in (5,10,20) and not mining_label else []))).df()
                frame=join(frame,out)
        factors=[f for f in p['factors'] if f in FEATURE_NAMES]
        if factors:
            release=p['release']
            df=recovery_month(self.settings,month) if release=='target_recovery_v1' else finance_month(month,settings=self.settings,version=release)
            cols={FEATURE_NAMES[f]:f for f in factors}
            # PIT 财务发布以信号日及稳定身份为键，面板已按公告版本取值；时钟来自同键 Mart。
            frame=join(frame,df[KEYS+list(cols)+['price_volume_valid']].rename(columns=cols))
            eligible=frame.entry_candidate & frame.features_valid & frame.feature_available_at.lt(frame.earliest_decision_at)
            if not eligible.eq(frame.pop('price_volume_valid')).all():
                raise ValueError('财务发布和冻结模型的量价候选不符')
        frame['decision']=pd.to_datetime(frame.earliest_decision_at,utc=True).dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)
        frame['maturity']=pd.to_datetime(frame[labels[1]],utc=True).dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)
        frame['target']=frame[labels[0]].where(frame[labels[2]])
        score=scoring_mask(frame,p)
        cols=KEYS+['decision','maturity','target']+p['factors']
        if include_entry_pool:
            frame['scorable']=score
            return frame.loc[frame.entry_candidate & frame.feature_available_at.lt(frame.earliest_decision_at),
                             cols+['scorable']].copy()
        return frame.loc[score,cols].copy()


def scoring_mask(frame,p):
    entry=frame.entry_candidate & frame.feature_available_at.lt(frame.earliest_decision_at)
    if p.get('candidate_policy','frozen_momentum')=='frozen_momentum':
        return entry & frame.features_valid
    # 可处理部分缺值的算法保留至少一项已选输入有效的行，纯 BP 只依赖 BP。
    available=np.isfinite(frame[p['factors']]).fillna(False)
    if p['candidate_policy']=='complete_factors':
        return entry & available.all(axis=1)
    return entry & available.any(axis=1)


def join(left,right,clocks=()):
    out=left.merge(right,on=KEYS,how='left',validate='one_to_one',sort=False,indicator=True,suffixes=('','_src'))
    if len(left)!=len(right) or not out.pop('_merge').eq('both').all() or not out[KEYS].equals(left[KEYS].reset_index(drop=True)):
        raise ValueError('分区的身份、代码、交易日或行序不一致')
    for c in clocks:
        a=pd.to_datetime(out[c],utc=True)
        b=pd.to_datetime(out.pop(c+'_src'),utc=True)
        if not (a.eq(b)|(a.isna()&b.isna())).all():
            raise ValueError('因子与信号时点不一致')
    return out


def frozen_scores(data,source):
    group='price_volume_v1' if '_' not in source else 'quarterly_v1'
    ref=data.pins['price'][group]['comparison']
    report=data.reader.json(ref)
    if report['status']!='complete' or data.reader.json(report['registration'])['plan_hash']!=report['plan_hash']:
        raise ValueError('预测来源未完整发布')
    for runref in report.get('experiments') or [report['experiment']]:
        run=data.reader.json(runref)
        if run.get('model_name')!=source and source not in run.get('cells',[]):
            continue
        if run['status']!='complete' or run['plan_hash']!=report['plan_hash']:
            raise ValueError('模型与预测登记不一致')
        prefix=('' if group=='price_volume_v1' else source+'/')+'predictions_'
        parts={}
        for name,part in run['outputs'].items():
            if name.startswith(prefix) and name.endswith('.parquet'):
                month=name[-15:-8]
                if not re.fullmatch(r'\d{4}-\d\d',month):
                    raise ValueError('无效的预测月份')
                parts.setdefault(month,[]).append(part)
        return dict(id=runref['sha256']+':'+source, name=source,horizon=20,source=runref,parts=parts)
    raise ValueError('冻结档案没有所选模型')


def save_frame(settings,directory,name,frame):
    path=directory/(name+'.parquet')
    parquet_new(frame,path)
    return file_reference(settings,path)


def save_json(settings,directory,name,record):
    path=directory/(name+'.json')
    json_new(path,record)
    return file_reference(settings,path)
