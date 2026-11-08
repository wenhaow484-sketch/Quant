"""四项财务指标的独立年龄政策、不可变登记与事件日面板。"""
from datetime import date
from importlib.metadata import version
from itertools import batched
from pathlib import Path
import platform

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import (KEYS,POLICY,available_boundaries,cached_terms,checkpoint,
                                      evaluate,registered)
from .csmar_indicator_quality import panel_inputs
from .experiment_plan import load_plan
from .lake import json_new,parquet_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .published_experiments import research_sources
from .replay_inputs import FrozenReader

PROTOCOL=PROJECT_ROOT/'config/csmar_four_age_experiment_v1.json'
NAMESPACE='csmar_four_age_v1'


def registration(settings,*,create=False):
    cfg=read(PROTOCOL)
    for item in ('parent_release','static_plan'):
        spec=cfg[item]
        if sha256(PROJECT_ROOT/spec['file'])!=spec['sha256']:
            raise ValueError('登记的父输入摘要已改变')
    parent=read(PROJECT_ROOT/cfg['parent_release']['file'])
    refs=research_sources()[cfg['reference_study']]['comparison']
    reader=FrozenReader(settings)
    report=reader.json(refs)
    plan=load_plan(PROJECT_ROOT/cfg['static_plan']['file'])
    m0=report['experiments'][0]
    old=reader.json(parent['panel'])
    policy=read(POLICY)
    selected=[s['id'] for s in policy['candidates'] if s['role']=='primary']
    if (sha256(POLICY)!=cfg['parent_protocol_sha256'] or old['dependencies']['protocol']!=sha256(POLICY)
        or policy['max_quarter_age_days']!=200 or cfg['ages']['primary']!=250 or cfg['ages']['control']!=200
        or selected!=cfg['indicators'] or m0['sha256']!=cfg['m0_sha256'] or report['plan_hash']!=plan.plan_hash):
        raise ValueError('父政策、四项代表或静态方案不一致')
    env={'python':platform.python_version(),**{k:version(k) for k in ('numpy','pandas','duckdb','xgboost','scipy')}}
    if env!=report['versions']:
        raise ValueError('运行环境与冻结基线不符')
    deps=dict(protocol=sha256(PROTOCOL),parent=cfg['parent_commit'],panel=parent['panel'],old_quality=parent['quality'],
              catalog=old['dependencies']['catalog'],keys=old['dependencies']['keys'],old_engine=old['dependencies'],
              study=refs,m0=m0,static_plan=cfg['static_plan']['sha256'],original_registration=report['registration'],
              plan_inputs=plan.inputs,environment=env)
    dest=settings.reports/NAMESPACE/'registrations'/fingerprint(deps)/'registration.json'
    if create:
        with exclusive_file_lock(settings.state/(NAMESPACE+'-register.lock')):
            if not dest.exists():
                dest.parent.mkdir(parents=True,exist_ok=True)
                json_new(dest,dict(dependencies=deps,protocol=cfg,training=plan.training,backtest=plan.backtest.record(),
                                   dates=plan.dates,registered_at=utc_now(),prior_200_diagnostics_seen=True))
    if read(dest)['dependencies']!=deps or read(dest)['protocol']!=cfg:
        raise ValueError('登记缺失或依赖不匹配')
    return dest,cfg,parent


def paths(settings):
    reg,cfg,parent=registration(settings)
    deps=dict(registration=file_reference(settings,reg),parent_panel=parent['panel'],age=cfg['ages']['primary'],
              ids=cfg['indicators'],implementation=sha256(Path(__file__)))
    return cfg,parent,deps,settings.mart/NAMESPACE/fingerprint(deps)


def four_states(issuer,security,days,bounds,specs,age):
    ledger=[]
    if issuer:
        cached_terms(issuer,ledger)
    states,locators=[],{}
    for day in available_boundaries(issuer,days,*bounds,age):
        stamp=pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(hours=15,minutes=1)
        row=dict(security_id=security,starts=day,period=None,first_disclosure=None)
        for spec in specs:
            _,table,col=spec['id'].split('.')
            f=evaluate(issuer,spec,stamp)
            if f.get('period'):
                row.update(period=f['period'],first_disclosure=f['first_disclosure'])
                if loc:=f.get('native_locator'):
                    locators[security,f['period'],table]=(loc['member'],loc['offset'])
            row[col]=f.get('value')
            row[col+'_status']=f.get('reason') or f['calculation']
            row[col+'_day']=f.get('last_public_day')
        states.append(row)
    return states,ledger,[(*k,*v) for k,v in locators.items()]


def shard(lib,ids,days,bounds,specs,out):
    issuers=lib.issuers(ids,lib.policy['first_period'],'2026-09-30')
    states,terms,native=[],[],[]
    for security in ids:
        s,t,n=four_states(issuers.get(security),security,days,bounds[security],specs,lib.policy['max_quarter_age_days'])
        states.extend(s)
        terms.extend(t)
        native.extend(n)
    outputs={}
    for name,frame in [('states',pd.DataFrame(states)),
            ('terms',pd.DataFrame(terms,columns=['security_id','period','term','first_used','reason','detail'])),
            ('native',pd.DataFrame(native,columns=['security_id','period','table_name','member','offset']))]:
        outputs[name]=out/(name+'.parquet')
        parquet_new(frame,outputs[name])
    return outputs,dict(issuers=len(ids),states=len(states),terms=len(terms),native=len(native))


def month(con,path,cols,out):
    con.read_parquet(path).project(','.join(KEYS)).create_view('frozen_keys',replace=True)
    terms=','.join(f's.{c},(s.{c} IS NOT NULL)::UTINYINT AS {c}_available,s.{c}_status,s.{c}_day' for c in cols)
    con.execute(f"""COPY (SELECT k.*,s.starts state_day,s.period::DATE report_period,
        s.first_disclosure::DATE first_disclosure,k.trade_date::DATE-s.period::DATE report_age_days,{terms}
        FROM frozen_keys k ASOF LEFT JOIN age_states s ON k.security_id=s.security_id AND
        k.feature_available_at::DATE>=s.starts ORDER BY k.trade_date,k.stock_code,k.security_id)
        TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""",[str(out)])
    actual=con.execute("""SELECT count(*),count(distinct(security_id,trade_date)),count_if(state_day IS NULL),
        count_if(report_age_days<0 OR strftime(feature_available_at,'%H:%M:%S')!='15:01:00')
        FROM read_parquet(?)""",[str(out)]).fetchall()[0]
    if actual[0]!=actual[1] or any(actual[2:]) or actual[0]!=con.execute('SELECT count(*) FROM frozen_keys').fetchall()[0][0]:
        raise ValueError('面板键、时钟或报告年龄无效')
    return {'panel':out},{'rows':actual[0]}


def build(settings):
    cfg,parent,deps,root=paths(settings)
    reader,old_path,old,months,_=panel_inputs(settings)
    if file_reference(settings,old_path)!=parent['panel']:
        raise ValueError('原面板不是登记的200日发布')
    lib,_=registered(settings)
    specs=[lib.specs[i] for i in cfg['indicators']]
    cols=[s['id'].split('.')[-1] for s in specs]
    with lib,exclusive_file_lock(settings.state/(NAMESPACE+'-panel.lock')):
        lib.policy=dict(lib.policy,max_quarter_age_days=deps['age'])
        lib.specs={s['id']:s for s in specs}
        if str(lib.through)!=cfg['ages']['correction_through']:
            raise ValueError('更正窗口发生变化')
        con=lib.con
        con.execute("SET TimeZone='Asia/Shanghai'")
        con.read_parquet(list(months.values())).project(','.join(KEYS)).create_view('all_keys')
        days=[x[0] for x in con.execute('SELECT DISTINCT trade_date::DATE FROM all_keys ORDER BY 1').fetchall()]
        bounds={k:(a,b) for k,a,b in con.execute('''SELECT security_id,min(trade_date)::DATE,max(trade_date)::DATE
            FROM all_keys GROUP BY 1 ORDER BY 1''').fetchall()}
        shards=[]
        for n,ids in enumerate(batched(bounds,100)):
            dest=root/'shards'/f'{n:03d}'
            checkpoint(settings,reader,dest,dict(panel=fingerprint(deps),securities=fingerprint(list(ids))),
                       lambda out:shard(lib,ids,days,bounds,specs,out))
            shards.append(file_reference(settings,dest/'manifest.json'))
            if n%10==0:
                print('issuer shard',n+1,flush=True)
        con.read_parquet([str(reader.file(reader.json(r)['outputs']['states'])) for r in shards],
                         union_by_name=True).create_view('age_states')
        refs={}
        for m,path in months.items():
            dest=root/'months'/m
            checkpoint(settings,reader,dest,dict(panel=fingerprint(deps),month=old['months'][m],shards=fingerprint(shards)),
                       lambda out:month(con,path,cols,out/'panel.parquet'))
            refs[m]=file_reference(settings,dest/'manifest.json')
        result=root/'manifest.json'
        if not result.exists():
            json_new(result,dict(kind='csmar_four_age_panel',dependencies=deps,months=refs,shards=shards,
                                 columns=cols,signal_days=len(days),published_at=utc_now()))
        elif read(result)['months']!=refs or read(result)['shards']!=shards:
            raise ValueError('已有面板引用冲突')
        return result


def inputs(settings):
    cfg,parent,deps,root=paths(settings)
    reader,old_path,old,months,prior=panel_inputs(settings)
    path=root/'manifest.json'
    new=read(path)
    if new['dependencies']!=deps or set(months)!=set(new['months']) or file_reference(settings,old_path)!=parent['panel']:
        raise ValueError('需要完整的独立250日面板及匹配父版本')
    current={m:str(reader.file(reader.json(r)['outputs']['panel'])) for m,r in new['months'].items()}
    chunks=[reader.json(r)['outputs'] for r in new['shards']]
    parts={k:[str(reader.file(ch[k])) for ch in chunks] for k in ('states','terms','native')}
    return reader,cfg,path,new,months,current,prior,parts
