"""后复权open增量Core：引用旧Core和确切Raw，不派生不存在的开盘价。"""
from pathlib import Path
from decimal import Decimal

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import read_reference
from .infra.hashing import fingerprint
from .config import within_root
from .cross_storage import read_core_reference
from .infra.hashing import sha256
from .infra.artifacts import read_json_reference, immutable_report, file_reference
from .market_period import month_bounds
from .research_dataset import KEY
from .research_storage import write_monthly_snapshot,attach_monthly_views,_digest

POLICY='shsz-post-open-Core-v1'
BRIDGE_POLICY='shsz-post-open-bridge-v1'
PRICE_QUANTUM_CEILING=0.0001


def consistent_same_bar_adjustment(post,ordinary):
    """只验证共同乘数存在，不用乘数生成open；容纳已实测的四位小数舍入。

    每个返回价的半个末位精度对应一个乘数区间，OHLC区间必须相交。
    更粗的供应商精度不自动放宽，跨请求/版本仍按原严格阈值比较。
    """
    a=np.asarray(post,dtype=float);b=np.asarray(ordinary,dtype=float)
    if a.shape!=b.shape or a.ndim!=2:raise ValueError('同日复权对照形状不符')
    if not np.isfinite(a).all() or not np.isfinite(b).all() or (a<=0).any() or (b<=0).any():raise ValueError('同日OHLC须为有限正数')
    quantum=np.array([[min(PRICE_QUANTUM_CEILING,10.**Decimal(str(float(v))).as_tuple().exponent) for v in row] for row in a])
    lower=((a-quantum/2)/b).max(axis=1);upper=((a+quantum/2)/b).min(axis=1)
    return lower<=upper+np.maximum(1.,np.abs(lower))*1e-12


def _open_fingerprint(frame):
    value=frame.copy()
    value['trade_date']=pd.to_datetime(value.trade_date).astype('datetime64[ns]')
    for col in ('stock_code','open_post_raw_batch_id','open_post_status'):value[col]=value[col].astype('string')
    value['open_post']=pd.to_numeric(value.open_post,errors='raise').astype(float)
    return _digest(value)


def build_open_core(settings,base_reference,raw_references):
    tables,quality=read_core_reference(settings,base_reference)
    index=tables['universe'][KEY].sort_values(KEY).reset_index(drop=True)
    plain=tables['daily_prices'].set_index(KEY);post=tables['adjusted_close'].set_index(KEY)
    candidates=[];used=[];outside=0;seen=set();conflicts=[]
    first,last=month_bounds(base_reference['period'])
    for reference in raw_references:
        params=reference.get('params',{})
        if (reference.get('method')!='get_stock_daily_post' or
            pd.Timestamp(params.get('start_date',first))>pd.Timestamp(last) or
            pd.Timestamp(params.get('end_date',last))<pd.Timestamp(first)):continue
        if reference['record']['batch_id'] in seen:continue
        seen.add(reference['record']['batch_id'])
        frame,meta=read_reference(settings,reference)
        if meta['method']!='get_stock_daily_post' or not {'symbol','date','open','close'}.issubset(frame):continue
        if meta['params'].get('st') is not True or meta['params'].get('indicator','')!='':raise ValueError('不能用筛选后的复权价格补字段')
        frame=frame.rename(columns={'symbol':'stock_code','date':'trade_date','open':'open_post','close':'raw_close_post'}).copy()
        frame['trade_date']=pd.to_datetime(frame.trade_date.astype(str),format='mixed')
        frame=frame.loc[frame.trade_date.dt.strftime('%Y-%m').eq(base_reference['period'])]
        if frame.duplicated(KEY).any():raise ValueError('open Raw存在重复业务键')
        match=pd.MultiIndex.from_frame(frame[KEY]).isin(pd.MultiIndex.from_frame(index))
        outside+=int((~match).sum());full=frame.loc[match].copy();frame=full[KEY+['open_post','raw_close_post']].copy()
        if frame.empty:continue
        for col in ('open_post','raw_close_post'):
            frame[col]=pd.to_numeric(frame[col],errors='raise')
            if not (np.isfinite(frame[col])&frame[col].gt(0)).all():raise ValueError('候选键的复权open/close不是有限正数')
        keys=pd.MultiIndex.from_frame(frame[KEY]);ordinary=plain.reindex(keys);selected=post.reindex(keys).close_post.to_numpy()
        vintage=np.isclose(frame.raw_close_post.to_numpy(),selected,rtol=1e-9,atol=0.)
        fields=['open','close']+([c for c in ('high','low') if c in full])
        source_columns=[{'open':'open_post','close':'raw_close_post'}.get(c,c) for c in fields]
        scale=consistent_same_bar_adjustment(full[source_columns].to_numpy(),ordinary[fields].to_numpy())
        if not (vintage&scale).all():conflicts.extend(frame.loc[~(vintage&scale),KEY].assign(trade_date=lambda f:f.trade_date.dt.strftime('%Y%m%d')).values.tolist())
        frame['open_post_raw_batch_id']=meta['batch_id'];candidates.append(frame);used.append(reference)
    result=index.copy();result['open_post']=np.nan
    result['open_post_raw_batch_id']=pd.Series(None,index=result.index,dtype=object)
    if candidates:
        combined=pd.concat(candidates,ignore_index=True)
        for col in ('open_post','raw_close_post'):
            bounds=combined.groupby(KEY)[col].agg(['min','max'])
            if not np.isclose(bounds['min'],bounds['max'],rtol=1e-9,atol=0.).all():raise ValueError('独立Raw复权价格有冲突，不自动选最新或归一化')
        chosen=combined.sort_values('open_post_raw_batch_id').drop_duplicates(KEY).set_index(KEY)
        keys=pd.MultiIndex.from_frame(result[KEY])
        result['open_post']=keys.map(chosen.open_post).to_numpy(dtype=float)
        result['open_post_raw_batch_id']=keys.map(chosen.open_post_raw_batch_id).to_numpy()
    warnings=pd.MultiIndex.from_frame(result[KEY]).map(tables['universe'].set_index(KEY).identity_warning).to_numpy(dtype=bool)
    result['open_post_verified']=result.open_post.notna()&~warnings
    result['open_post_status']=np.where(warnings,'historical_identity_conflict',np.where(result.open_post.notna(),'verified_same_bar_and_close_vintage','missing_open_raw'))
    if conflicts:
        bad_keys=pd.MultiIndex.from_tuples([(c,pd.Timestamp(d)) for c,d in conflicts])
        bad=pd.MultiIndex.from_frame(result[KEY]).isin(bad_keys)
        result.loc[bad,'open_post_verified']=False;result.loc[bad,'open_post_status']='post_open_conflict'
    result.loc[~result.open_post_verified,'open_post']=np.nan
    result['research_ready']=False
    report={'policy_version':POLICY,'period':base_reference['period'],'base_core':base_reference,'raw_references':used,
        'expected_security_days':len(result),'verified_open_rows':int(result.open_post_verified.sum()),
        'coverage_complete':bool(result.open_post_verified.all()),'status_counts':result.open_post_status.value_counts().astype(int).to_dict(),
        'outside_base_candidate_raw_rows':outside,'financial_conflict_keys':conflicts,'financial_pass':not conflicts,
        'frame_fingerprint':_open_fingerprint(result),'research_ready':False,'structural_pass':True,
        'price_adjustment':'pandadata_post_open_price_not_verified_cashflow_total_return',
        'same_bar_rounding_quantum_ceiling':PRICE_QUANTUM_CEILING,
        'validation_scope':'same-key base close vintage and same-day ordinary/post OHLC multiplier; cross-month open requires separate independent evidence'}
    return result,report


def publish_open_core(settings,frame,report):
    if (report.get('policy_version')!=POLICY or not report.get('structural_pass') or not report.get('financial_pass') or
        report.get('research_ready') is not False or _open_fingerprint(frame)!=report.get('frame_fingerprint')):
        raise ValueError('open Core价态/版本质量门未通过')
    base,_=read_core_reference(settings,report['base_core'])
    if not frame[KEY].equals(base['universe'][KEY].sort_values(KEY).reset_index(drop=True)):raise ValueError('open增量不能改变原候选池')
    root=within_root(settings.core,'candidate/post_open_'+report['period'].replace('-',''))
    quality=file_reference(settings,immutable_report(settings,'post_open_Core_quality',report))
    snapshot=write_monthly_snapshot(settings,{'post_open':frame},[report['base_core'],quality],root=root,allowed_tables=('post_open',),policy_version=POLICY)
    selection={'kind':POLICY,'period':report['period'],'root':root.relative_to(settings.warehouse).as_posix(),
        'base_core':report['base_core'],'quality':quality,'manifest':file_reference(settings,Path(snapshot['manifest'])),'research_ready':False}
    return file_reference(settings,immutable_report(settings,'post_open_Core_selection',selection))


def read_open_core(settings,reference):
    selected=read_json_reference(settings,reference)
    if selected.get('kind')!=POLICY or selected.get('research_ready') is not False:raise ValueError('open Core选择不符')
    report=read_json_reference(settings,selected['quality']);read_json_reference(settings,selected['manifest'])
    if (report.get('financial_pass') is not True or report.get('structural_pass') is not True or report.get('research_ready') is not False or
        report.get('base_core')!=selected['base_core'] or selected['period']!=report['period'] or selected['period']!=selected['base_core']['period']):
        raise ValueError('open Core金融质量或基础版本不符')
    for raw in report['raw_references']:
        meta=read_json_reference(settings,{'path':raw['record']['manifest_path'],'sha256':raw['record']['manifest_sha256']})
        if meta['batch_id']!=raw['record']['batch_id'] or sha256(within_root(settings.warehouse,meta['parquet_path']))!=meta['parquet_sha256']:
            raise ValueError('open Core原始证据哈希不符')
    tables,base_quality=read_core_reference(settings,selected['base_core'])
    root=within_root(settings.warehouse,selected['root'])
    if not root.is_relative_to(settings.core/'candidate'):raise ValueError('open Core目录越界')
    with duckdb.connect() as con:
        attach_monthly_views(con,root,within_root(settings.warehouse,selected['manifest']['path']),table_names=('post_open',),schema='selected_open')
        frame=con.execute('SELECT * FROM selected_open.post_open ORDER BY stock_code,trade_date').fetchdf()
    if _open_fingerprint(frame)!=report['frame_fingerprint']:raise ValueError('open Core内容指纹不符')
    if not frame[KEY].equals(tables['universe'][KEY].sort_values(KEY).reset_index(drop=True)):raise ValueError('open Core候选键不符')
    tables['post_open']=frame.merge(tables['adjusted_close'][KEY+['close_post']],on=KEY,validate='one_to_one')
    return tables,report,base_quality


def query_open_core(settings,reference,sql):
    statements=duckdb.extract_statements(sql)
    if len(statements)!=1 or statements[0].type!=duckdb.StatementType.SELECT:raise ValueError('只接受单条SELECT')
    tables,_,_=read_open_core(settings,reference)
    with duckdb.connect() as con:
        con.execute('CREATE SCHEMA post_open_core')
        for name,key in [('adjusted_prices','post_open'),('daily_prices','daily_prices'),('universe','universe'),('status_daily','status_daily')]:
            con.register('_'+name,tables[key]);con.execute('CREATE VIEW post_open_core.'+name+' AS SELECT * FROM _'+name)
        return con.execute(sql).fetchdf()


def open_bridge(settings,core_references,probe_reference,calendar,*,core_cache=None):
    if len(core_references)!=2:raise ValueError('open桥接只接受两个相邻月')
    selected=[read_json_reference(settings,r) for r in core_references];periods=[s['period'] for s in selected]
    if periods!=sorted(periods) or pd.Period(periods[0],freq='M')+1!=pd.Period(periods[1],freq='M'):raise ValueError('open桥接月份不相邻')
    frame,meta=read_reference(settings,probe_reference);params=meta['params']
    if (meta['method']!='get_stock_daily_post' or params.get('start_date')!=month_bounds(periods[0])[0] or
        params.get('end_date')!=month_bounds(periods[1])[1] or params.get('st') is not True or params.get('indicator','')!='' or
        not {'symbol','date','open','close'}.issubset(frame)):
        raise ValueError('open桥接请求范围或字段不符')
    tables=[];retired={};base_references=[]
    for ref in core_references:
        key=fingerprint(ref)
        if core_cache is not None and key in core_cache:data,quality,base=core_cache[key]
        else:
            data,quality,base=read_open_core(settings,ref)
            if core_cache is not None:core_cache[key]=(data,quality,base)
        if any(r['record']['batch_id']==meta['batch_id'] for r in quality['raw_references']):raise ValueError('不能用Core自身输入冒充独立核验')
        tables.append(data['post_open'])
        base_references.append(quality['base_core'])
        retired.update({x['stock_code']:pd.Timestamp(x['known_delisting_date']) for x in base.get('known_later_delisted_coverage',[])})
    codes=params['symbol'];codes=[codes] if isinstance(codes,str) else codes
    expected=pd.concat(tables,ignore_index=True).loc[lambda f:f.stock_code.isin(codes)]
    if expected.empty or not expected.open_post_verified.all():raise ValueError('核验范围存在未验证开盘价')
    probe=frame.rename(columns={'symbol':'stock_code','date':'trade_date','open':'open_post','close':'close_post'})[KEY+['open_post','close_post']].copy()
    probe['trade_date']=pd.to_datetime(probe.trade_date.astype(str),format='mixed')
    if probe.duplicated(KEY).any():raise ValueError('open桥接重复业务键')
    from .identity_alias import quarantine_alias_prices
    probe,aliases=quarantine_alias_prices(settings,base_references,pd.concat(tables,ignore_index=True),probe,columns=['open_post','close_post'])
    actual=pd.MultiIndex.from_frame(probe[KEY]);keys=pd.MultiIndex.from_frame(expected[KEY])
    outside=probe.loc[~actual.isin(keys)]
    if len(outside) and not all(c in retired and d>=retired[c] for c,d in outside[KEY].itertuples(index=False,name=None)):
        raise ValueError('open桥接有未解释池外键')
    if not keys.isin(actual).all():raise ValueError('open桥接缺少预期键')
    values=probe.set_index(KEY).reindex(keys);differences={}
    for col in ('open_post','close_post'):
        a=expected[col].to_numpy();b=values[col].to_numpy()
        if not np.isfinite(b).all() or not np.isclose(a,b,rtol=1e-9,atol=0.).all():raise ValueError('独立open/close价格尺度或版本冲突')
        differences[col]=float(np.max(np.abs(a-b)))
    days=pd.DatetimeIndex(pd.to_datetime(calendar))
    if not expected.trade_date.isin(days).all():raise ValueError('open桥接日历不完整')
    report={'kind':BRIDGE_POLICY,'periods':periods,'core_references':core_references,'probe_reference':probe_reference,
        'calendar_hash':fingerprint(days.strftime('%Y%m%d').tolist()),'symbols':sorted(set(expected.stock_code)),
        'expected_keys':len(expected),'verified_keys':len(expected),'outside_known_delisting_keys':len(outside),
        'maximum_price_differences':differences,'pass':True,'research_ready':False}
    if aliases:report['outside_verified_alias_keys']=aliases
    return report


def read_open_bridge(settings,reference,calendar,*,core_cache=None):
    saved=read_json_reference(settings,reference)
    if saved.get('kind')!=BRIDGE_POLICY or open_bridge(settings,saved['core_references'],saved['probe_reference'],calendar,core_cache=core_cache)!=saved:
        raise ValueError('open桥接证据不符')
    return saved
