"""Immutable custom windows with independent checks against two existing frozen columns."""
from pathlib import Path
from uuid import uuid4
import json

import duckdb
import numpy as np
import pandas as pd

from .cross_month import build_cross_month
from .experiment_samples import KEYS
from .lab_data import save_frame
from .lab_store import digest
from .infra.hashing import sha256
from .infra.artifacts import json_new
from .locking import exclusive_file_lock
from .ml_mart import history_components
from .open_returns import build_open_labels,window_requirements
from .identity_alias import OLD,ALIAS,EFFECTIVE,SECURITY_ID,OFFICIAL_SHA,POLICY,TRANSITION_POLICY


def frozen_identity(data):
    """已发布 Mart 的身份关系，逐月复核引用、官方原件、冻结价态证据及最终逐键身份。"""
    refs=None
    for month in data.marts.values():
        value=data.reader.json(month)['identity_evidence']
        if refs is not None and refs!=value:
            raise ValueError('月份之间的身份发布不同')
        refs=value
    if not refs:
        return None
    periods={}
    transition=None
    for ref in refs:
        v=data.reader.json(ref)
        if (v['kind'] not in (POLICY,TRANSITION_POLICY) or v['period'] in periods
                or (v['old_code'],v['alias_code'],v['effective_date'],v['security_id'])!=(OLD,ALIAS,EFFECTIVE,SECURITY_ID)
                or not all(x['exact_equal'] for x in [*v['comparisons'].values(),*v['state_checks'].values()])):
            raise ValueError('冻结身份关系或价态证据不符')
        official=data.reader.json(v['official_evidence'])
        if official['document']['sha256']!=OFFICIAL_SHA:
            raise ValueError('身份公告版本不符')
        data.reader.file(official['document'])
        original=data.reader.json(v['original_price_plan'])
        for probe in [*v['price_probes'],*[r for r in original['reuse'] if r['method'] in v['state_checks']]]:
            raw=probe['record']
            meta=data.reader.json(dict(path=raw['manifest_path'],sha256=raw['manifest_sha256']))
            if meta['batch_id']!=raw['batch_id']:
                raise ValueError('身份价格或状态证据的批次不符')
            data.reader.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256']))
        periods[v['period']]=ref['sha256']
        if v['kind']==TRANSITION_POLICY:
            if transition or not v['transition_checks']['post_open_close_scale_continuous']:
                raise ValueError('身份转换记录不符')
            transition=ref['sha256']
    return dict(references=refs,old_code=OLD,new_code=ALIAS,security_id=SECURITY_ID,effective_date=EFFECTIVE,
                period_evidence=periods,transition_evidence=transition)


def prepare_month(data,month,horizon,custom):
    custom=sorted(set(custom))
    source=dict(acceptance=data.plan.inputs['acceptance'],mart=data.marts[month],month=month,horizon=horizon,
                momentum=custom,clock=data.clock['calendar_sha256'],implementation={f:sha256(Path(__file__).with_name(f))
                for f in ('lab_windows.py','ml_mart.py','open_returns.py','cross_month.py','return_identity.py')})
    folder=data.settings.warehouse/'models'/'research_lab_v1'/'windows'/digest(source)
    manifest=folder/'window.json'
    with exclusive_file_lock(folder/'publish.lock'):
        if manifest.exists():
            record=json.loads(manifest.read_text('utf8'))
            if record['source']!=source:
                raise ValueError('窗口缓存来源不一致')
            data.reader.file(record['data'])
        else:
            record=calculate(data,month,horizon,custom,folder,source)
            json_new(manifest,record)
    data.prepared[digest(source)]=record
    return record


def calculate(data,month,h,custom,folder,source):
    if data.components is None:
        data.components=history_components(data.settings,data.history,data.calendar)
    _,load,bridge=data.components
    if not hasattr(data,'window_identity'):
        data.window_identity=frozen_identity(data)
    window=window_requirements(data.calendar,month,horizons=sorted({5,h}),feature_horizons=sorted({20,*custom}))
    months=data.history['monthly']
    context=[p for p in window['required_months'] if p in months]
    days=data.calendar[data.calendar.strftime('%Y-%m').isin(window['required_months'])]
    items={p:load(p) for p in context}
    tables={k:pd.concat([item[0][k] for item in items.values()],ignore_index=True) for k in items[month][0]}
    listed,retired={},{}
    for p,(_,ls,ds) in items.items():
        if p<=month:
            listed.update(ls)
        retired.update(ds)
    coverage=[bridge((a,b)) for a,b in zip(context,context[1:])]
    features,_=build_cross_month(tables,days,target_period=month,source_versions=[months[p]['base_core'] for p in context],
        listed=listed,identity_evidence=data.window_identity,extra_momentum=custom)
    labels,_=build_open_labels(features,tables,days,target_period=month,
        source_versions=[dict(period=p,selection=months[p]['open_selection']) for p in context],
        horizons=sorted({5,h}),default_horizon=h,bridge_coverage=coverage,delisted=retired,identity_evidence=data.window_identity)
    with duckdb.connect() as con:
        cols=KEYS+['mom_20','momentum_status_20','label_open_post_5','label_open_post_status_5']
        base=con.read_parquet(str(data.month_path(month))).project(','.join(cols)).df()
    for k in KEYS+['mom_20','momentum_status_20']:
        pd.testing.assert_series_equal(base[k],features[k],check_dtype=False,check_exact=True)
    for k in ('label_open_post_5','label_open_post_status_5'):
        pd.testing.assert_series_equal(base[k],labels[k],check_dtype=False,check_exact=True)
    columns=KEYS+[f'label_open_post_{suffix}{h}' for suffix in ('','available_at_','exit_date_','status_','valid_')]
    result=labels[columns].copy()
    result['feature_available_at']=features.feature_available_at
    counts={}
    statuses={}
    for n in custom:
        for key in (f'mom_{n}',f'momentum_status_{n}'):
            result[key]=features[key]
        counts[f'mom_{n}']=int(result[f'mom_{n}'].notna().sum())
        statuses[f'mom_{n}']=result[f'momentum_status_{n}'].value_counts().to_dict()
    counts[f'label_{h}']=int(result[f'label_open_post_valid_{h}'].sum())
    statuses[f'label_{h}']=result[f'label_open_post_status_{h}'].value_counts().to_dict()
    return dict(source=source,data=save_frame(data.settings,folder,uuid4().hex,result),
                rows=len(result),effective=counts,statuses=statuses,reference_checks=['label_open_post_5','mom_20'])
