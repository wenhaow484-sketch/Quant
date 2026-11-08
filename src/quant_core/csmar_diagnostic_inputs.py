"""核验诊断实际使用的已发布 Mart、五个量价特征和市场时钟。"""
from pathlib import Path

import pandas as pd

from .bulk_month import fingerprint
from .experiment_plan import ExperimentPlan
from .market_cache import evidence_id,read_evidence
from .open_returns import window_requirements
from .published_experiments import PublicationReader
from .research_cache import calendar_from_cache


def accepted_calendar(settings,reader,plan,marts):
    acceptance=reader.json(plan.inputs['acceptance'])
    comparison=reader.json(plan.inputs['corrected_comparison'])
    ref=comparison['input_snapshot']
    snapshot=reader.json(ref)
    if (not acceptance.get('pass') or comparison.get('status')!='complete' or
        ref!=comparison['outputs']['frozen_inputs.json'] or snapshot['acceptance']!=plan.inputs['acceptance'] or
        set(snapshot['periods'])!=set(marts) or set(acceptance['monthly'])!=set(marts)):
        raise ValueError('缺少与本研究一致的冻结市场日历')
    accepted={}
    for m in sorted(marts):
        month=acceptance['monthly'][m]
        accepted[m]=pd.DatetimeIndex(pd.to_datetime([r['trade_date'] for r in month['daily_coverage']]))
        if month['base_core']['quality'] not in snapshot['quality_references']:
            raise ValueError('月份验收不属于冻结日历版本')
        q=reader.json(month['base_core']['quality'])
        raw={k:v for k,v in q['calendar_source']['reference'].items() if k!='source_catalog'}
        if q['period']!=m or raw not in snapshot['calendar_references']:
            raise ValueError('月份指向其他日历版本')
    days=set()
    missing=[]
    for item in snapshot['calendar_references']:
        try:
            frame,meta=read_evidence(settings,item)
        except FileNotFoundError:
            if item.get('kind')!='legacy' or item.get('method')!='get_trade_cal' or item['params'].get('exchange')!='SH':
                raise
            # 原始字节缺档时，只接受同一已签入冻结清单的交易日向量；完整摘要和70个月窗口均须一致。
            a,b=(pd.Timestamp(item['params'][k]) for k in ('start_date','end_date'))
            span=pd.period_range(a,b,freq='M').astype(str).tolist()
            if a.day!=1 or b!=b+pd.offsets.MonthEnd(0) or not set(span)<=accepted.keys():
                raise ValueError('缺档日历未被完整冻结月份覆盖')
            for month in span:
                days.update(accepted[month])
            missing.append(dict(path=item['path'],sha256=item['sha256'],manifest=item['manifest'],
                                manifest_sha256=item['manifest_sha256'],months=span))
        else:
            days.update(calendar_from_cache([(frame,meta|{'evidence_id':evidence_id(item)})]))
    calendar=pd.DatetimeIndex(sorted(days))
    digest=fingerprint(calendar.strftime('%Y%m%d').tolist())
    if digest!=snapshot['calendar_sha256']:
        raise ValueError('冻结交易日向量哈希不一致')
    periods=calendar.strftime('%Y-%m')
    for m,source in marts.items():
        month=reader.json(source)
        window=window_requirements(calendar,m,horizons=tuple(map(int,month['labels'])))
        actual=calendar[periods.isin(window['required_months'])]
        if (not calendar[periods==m].equals(accepted[m]) or month['period']!=m or
            month['calendar_hash']!=fingerprint(actual.strftime('%Y%m%d').tolist()) or
            month['acceptance']!=plan.inputs['acceptance']):
            raise ValueError('冻结Mart窗口、验收日序列或来源冲突：'+m)
    return calendar,dict(snapshot=ref,calendar_sha256=digest,sessions=len(calendar),verified_months=len(marts),
                         unavailable_legacy_sources=missing)


class DiagnosticInputs:
    """读取本次需要的已登记输入。模型权重、历史账户输出不参与指标报价诊断。"""
    def __init__(self,settings,reference):
        self.reader=reader=PublicationReader(settings)
        comparison=reader.json(reference)
        self.plan=plan=ExperimentPlan.from_record(comparison['configuration'])
        registration=reader.json(comparison['registration'])
        if (comparison['kind']!='price_volume_comparison_v1' or comparison['status']!='complete' or
            comparison['research_ready'] is not False or comparison['plan_hash']!=plan.plan_hash or
            registration['plan_hash']!=plan.plan_hash or reader.json(registration['plan'])!=plan.record()):
            raise ValueError('冻结量价方案及登记冲突')
        audits=[]
        for ref in comparison['experiments']:
            run=reader.json(ref)
            if (run['kind']!='price_volume_experiment_v1' or run['status']!='complete' or
                run['plan_hash']!=plan.plan_hash or run['registration']!=comparison['registration']):
                raise ValueError('冻结量价输入来源不一致')
            audits.append(run['feature_audit'])
        if not audits or any(ref!=audits[0] for ref in audits):
            raise ValueError('量价特征来源不唯一')
        audit=reader.json(audits[0])
        baseline=reader.json(plan.inputs['baseline'])
        if (audit['status']!='complete' or audit['plan_hash']!=plan.plan_hash or
            audit['registration']!=comparison['registration'] or baseline['acceptance']!=plan.inputs['acceptance']):
            raise ValueError('原特征审计或候选来源冲突')
        self.marts={Path(r['path']).stem:r for r in baseline['partitions']}
        self.extras={}
        for ref in audit['features']:
            part=reader.json(ref)
            m=part['dependencies']['period']
            if (part['status']!='complete' or part['research_ready'] is not False or
                part['dependencies']['definitions']!=plan.features['definitions'] or m in self.extras):
                raise ValueError('量价月分区口径或状态冲突')
            self.extras[m]=(ref,part)
        if set(self.marts)!=set(self.extras) or len(self.marts)!=len(baseline['partitions']):
            raise ValueError('量价分区缺月或重复')
        self.calendar,self.clock=accepted_calendar(settings,reader,plan,self.marts)
        self.sources=dict(comparison=reference,feature_audit=audits[0],registration=comparison['registration'],
                          baseline=plan.inputs['baseline'],acceptance=plan.inputs['acceptance'])
