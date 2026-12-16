"""已确认300114/302132单例：生效前别名及切换月，独立价态证据必需。"""
import numpy as np
import pandas as pd

from .bulk_capacity import PRICE_METHODS,PLAIN_FIELDS
from .bulk_month import load_month_plan,read_reference,task_quality
from .bulk_universe_review import review_status_matrices
from .config import within_root
from .infra.hashing import sha256
from .infra.parquet import parquet_new
from .infra.artifacts import read_json_reference, file_reference, immutable_report

OLD='300114.SZ'
ALIAS='302132.SZ'
EFFECTIVE='2025-02-17'
SECURITY_ID='SZSE:300114'
POLICY='verified-300114-302132-prechange-v1'
TRANSITION_POLICY='verified-300114-302132-transition-v2'
OFFICIAL_URL='https://disc.static.szse.cn/disc/disk03/finalpage/2025-02-15/cedb693a-f5ee-4463-9682-ea33d406b569.PDF'
OFFICIAL_SHA='dd68049c48df826848f361fd9e7b23dd20b6805144a2e5bc36e54db638611488'


def make_resolution(settings,original_price_plan,official_evidence,price_probes):
    """官方身份＋本月两代码独立价格＋已有状态同时通过，才能收敛同一证券。"""
    return _make_resolution(settings,original_price_plan,official_evidence,price_probes,transition=False)


def make_transition_resolution(settings,original_price_plan,official_evidence,price_probes):
    """仅核验官方切换月：旧代码生效前、新代码含历史回填；不扩为全市场映射。"""
    return _make_resolution(settings,original_price_plan,official_evidence,price_probes,transition=True)


def _make_resolution(settings,original_price_plan,official_evidence,price_probes,*,transition):
    official=read_json_reference(settings,official_evidence)
    if (official.get('source_url')!=OFFICIAL_URL or official.get('old_code')!=OLD or official.get('new_code')!=ALIAS or
        official.get('effective_date')!=EFFECTIVE or official.get('same_issuer') is not True or official.get('share_carryover') is not True or
        official.get('document',{}).get('sha256')!=OFFICIAL_SHA or
        sha256(within_root(settings.warehouse,official['document']['path']))!=OFFICIAL_SHA):
        raise ValueError('官方代码身份或原始公告不符')
    parent,pool=load_month_plan(settings,within_root(settings.warehouse,original_price_plan['path']))
    read_json_reference(settings,original_price_plan)
    if parent['source'].get('identity_resolution') or (not transition and pd.Timestamp(parent['calendar'][-1])>=pd.Timestamp(EFFECTIVE)):
        raise ValueError('仅允许本月已核验的变码生效前原始池，不覆盖过渡或生效后月份')
    days=pd.DatetimeIndex(pd.to_datetime(parent['calendar']))
    before=days[days<pd.Timestamp(EFFECTIVE)];after=days[days>=pd.Timestamp(EFFECTIVE)]
    if transition and (not len(before) or not len(after)):raise ValueError('切换月必须同时包含官方生效前后市场交易日')
    if transition and after[0]!=pd.Timestamp(EFFECTIVE):raise ValueError('切换月日历缺少官方生效交易日')
    expected_days={OLD:before if transition else days,ALIAS:days}
    for code in (OLD,ALIAS):
        part=pool.loc[pool.stock_code.eq(code)]
        if len(part)!=len(expected_days[code]) or set(part.trade_date)!=set(expected_days[code]):raise ValueError('两代码历史候选日期不完整或不符已核验切换形状')
    frames={};references={};batch_ids=set()
    for reference in price_probes:
        frame,meta=read_reference(settings,reference);method=meta['method'];params=meta['params']
        if method not in PRICE_METHODS or params.get('symbol') not in ([OLD],[ALIAS]):raise ValueError('必须分别独立请求两个代码')
        code=params['symbol'][0];key=(method,code)
        if key in frames or meta['batch_id'] in batch_ids:raise ValueError('别名证据请求重复')
        if (params.get('start_date')!=parent['period'].replace('-','')+'01' or
            params.get('end_date')!=pd.Period(parent['period']).end_time.strftime('%Y%m%d') or
            params.get('st') is not True or params.get('indicator')!='' or
            params.get('fields')!=([] if method==PRICE_METHODS[0] else parent.get('post_fields',['symbol','date','close'])) or
            not task_quality({'method':method,'params':params},pool,frame)['pass']):
            raise ValueError('别名价格参数、覆盖或金融质量未通过')
        value=frame.copy();value['date']=pd.to_datetime(value.date.astype(str),format='mixed')
        value=value.set_index('date').sort_index()
        if list(value.index)!=list(expected_days[code]):raise ValueError('别名价格日期不完整')
        frames[key]=value;references[key]=reference;batch_ids.add(meta['batch_id'])
    if set(frames)!={(m,c) for m in PRICE_METHODS for c in (OLD,ALIAS)}:raise ValueError('普通和后复权独立证据不足')
    comparisons={}
    for method in PRICE_METHODS:
        fields=PLAIN_FIELDS if method==PRICE_METHODS[0] else (['open','close'] if parent.get('post_fields') else ['close'])
        overlap=expected_days[OLD]
        a=frames[(method,OLD)].loc[overlap,fields].apply(pd.to_numeric,errors='coerce').to_numpy(dtype=float)
        b=frames[(method,ALIAS)].loc[overlap,fields].apply(pd.to_numeric,errors='coerce').to_numpy(dtype=float)
        if not np.isfinite(a).all() or not np.array_equal(a,b):raise ValueError('别名量价/复权价格冲突，不做比例猜测或归一化')
        comparisons[method]=({'rows_by_code':{c:len(expected_days[c]) for c in (OLD,ALIAS)},'compared_overlap_rows':len(overlap)}
            if transition else {'rows_per_code':len(days)})|{'fields':list(fields),'exact_equal':True}
    state_checks={}
    for reference in parent['reuse']:
        method=reference['method']
        if method not in ('get_suspended_list','get_st_list'):continue
        frame,_=read_reference(settings,reference);field='is_suspended' if method=='get_suspended_list' else 'is_st'
        if not task_quality({'method':method,'params':reference['params']},pool,frame)['pass']:
            raise ValueError('别名状态未知或质量不完整')
        value=frame.copy();value['date']=pd.to_datetime(value.date.astype(str),format='mixed')
        a=value.loc[value.symbol.eq(OLD)].set_index('date').sort_index()
        b=value.loc[value.symbol.eq(ALIAS)].set_index('date').sort_index()
        if list(a.index)!=list(days) or list(b.index)!=list(days) or not a[field].equals(b[field]):raise ValueError('别名状态证据冲突或不完整')
        state_checks[method]={'rows_per_code':len(days),'exact_equal':True}
    if len(state_checks)!=2:raise ValueError('两类状态证据不足')
    result={'kind':TRANSITION_POLICY if transition else POLICY,'original_price_plan':original_price_plan,'original_source':parent['source'],
        'period':parent['period'],'campaign':parent['campaign'],'official_evidence':official_evidence,
        'price_probes':list(price_probes),'comparisons':comparisons,'state_checks':state_checks,
        'old_code':OLD,'alias_code':ALIAS,'effective_date':EFFECTIVE,'security_id':SECURITY_ID,
        'absorbed_alias_security_days':len(before) if transition else len(days),'research_ready':False}
    if transition:
        if parent.get('post_fields')!=['symbol','date','open','close']:raise ValueError('切换月必须独立核验后复权open与close')
        old=frames[(PRICE_METHODS[0],OLD)].loc[before[-1]];new=frames[(PRICE_METHODS[0],ALIAS)].loc[after[0]]
        old_post=frames[(PRICE_METHODS[1],OLD)].loc[before[-1]];new_post=frames[(PRICE_METHODS[1],ALIAS)].loc[after[0]]
        from .post_open_core import consistent_same_bar_adjustment
        if old.close!=new.pre_close or not consistent_same_bar_adjustment(
            [[old_post.open,old_post.close,new_post.open,new_post.close]],[[old.open,old.close,new.open,new.close]])[0]:
            raise ValueError('代码切换前收衔接或后复权open/close尺度冲突')
        result['transition_checks']={'last_old_trade_date':before[-1].strftime('%Y%m%d'),'first_new_trade_date':after[0].strftime('%Y%m%d'),
            'old_code_days':len(before),'new_code_days':len(after),'ordinary_pre_close_carryover':True,'post_open_close_scale_continuous':True}
    return result


def read_resolution(settings,reference):
    value=read_json_reference(settings,reference)
    factory=make_transition_resolution if value.get('kind')==TRANSITION_POLICY else make_resolution
    if value.get('kind') not in (POLICY,TRANSITION_POLICY) or factory(settings,value['original_price_plan'],value['official_evidence'],value['price_probes'])!=value:
        raise ValueError('身份修复证据或验证结论不符')
    return value


def quarantine_alias_prices(settings,references,expected,probe,*,columns):
    """只隔离独立桥接中的已证实未来别名；价态证据及同日价格必须完全一致。"""
    key=['stock_code','trade_date'];keys=pd.MultiIndex.from_frame(expected[key])
    outside=~pd.MultiIndex.from_frame(probe[key]).isin(keys)
    candidate=outside&probe.stock_code.eq(ALIAS)&probe.trade_date.lt(EFFECTIVE)
    if not candidate.any():return probe,[]
    resolutions={}
    for reference in references:
        quality=read_json_reference(settings,reference['quality'])
        source=quality.get('source',{}).get('identity_resolution')
        if not source:continue
        value=read_resolution(settings,source)
        if value['period'] in resolutions and resolutions[value['period']][0]!=source:raise ValueError('桥接身份来源冲突')
        resolutions[value['period']]=(source,value)
    indexed=expected.set_index(key);removed=[];indexes=[]
    for index,row in probe.loc[candidate].iterrows():
        period=row.trade_date.strftime('%Y-%m');canonical=(OLD,row.trade_date)
        if period not in resolutions or canonical not in indexed.index:continue
        source,value=resolutions[period]
        a=pd.to_numeric(row[list(columns)],errors='coerce').to_numpy(dtype=float)
        b=pd.to_numeric(indexed.loc[canonical,list(columns)],errors='coerce').to_numpy(dtype=float)
        if not np.isfinite(a).all() or not np.array_equal(a,b):raise ValueError('桥接别名价格与已验证历史代码不一致')
        indexes.append(index);removed.append({'raw_key':[ALIAS,row.trade_date.strftime('%Y%m%d')],
            'canonical_key':[OLD,row.trade_date.strftime('%Y%m%d')],'identity_resolution':source,'verified_columns':list(columns)})
    return probe.drop(index=indexes),removed


def canonical_pool(pool,resolution,reference):
    """只吸收有同月独立证据的未来别名行，保留原有效代码及全部其他证券。"""
    if pool.duplicated(['stock_code','trade_date']).any():raise ValueError('原始池键重复')
    transition=resolution.get('kind')==TRANSITION_POLICY
    removed=pool.stock_code.eq(ALIAS)&(pool.trade_date.lt(EFFECTIVE) if transition else True)
    if int(removed.sum())!=resolution['absorbed_alias_security_days']:raise ValueError('吸收范围与已核验证据不符')
    result=pool.loc[~removed].copy().reset_index(drop=True)
    known=result.stock_code.isin((OLD,ALIAS)) if transition else result.stock_code.eq(OLD)
    if result.loc[known,'identity_warning'].any():raise ValueError('不能清除有效代码的其他身份警报')
    result['security_id']=result.stock_code.astype(str)
    result['identity_source_symbols']=result.stock_code.astype(str)
    result['identity_resolution_id']=pd.Series(None,index=result.index,dtype=object)
    result.loc[known,'security_id']=SECURITY_ID
    if transition:
        symbols=pool.loc[pool.stock_code.isin((OLD,ALIAS))].groupby('trade_date').stock_code.agg(lambda v:'|'.join(sorted(set(v))))
        result.loc[known,'identity_source_symbols']=result.loc[known,'trade_date'].map(symbols)
        valid=(result.stock_code.eq(OLD)&result.trade_date.lt(EFFECTIVE))|(result.stock_code.eq(ALIAS)&result.trade_date.ge(EFFECTIVE))
        if int((valid&known).sum())!=resolution['transition_checks']['old_code_days']+resolution['transition_checks']['new_code_days']:
            raise ValueError('切换月有效交易代码或证券日不完整')
    else:result.loc[known,'identity_source_symbols']=OLD+'|'+ALIAS
    result.loc[known,'identity_resolution_id']=reference['sha256']
    if result.duplicated(['security_id','trade_date']).any():raise ValueError('同一稳定身份重复计入')
    return result


def derive_market_pool(settings,bootstrap,pool,source,review_reference,state_references,resolution_reference):
    resolution=read_resolution(settings,resolution_reference)
    if (resolution['period']!=bootstrap['period'] or resolution['campaign']!=bootstrap['campaign'] or
        resolution['original_source']!=source):raise ValueError('身份修复不对应当前原始冻结池')
    derived=canonical_pool(pool,resolution,resolution_reference)
    from .infra.hashing import fingerprint
    digest=fingerprint({'source':source,'resolution':resolution_reference})
    folder=within_root(settings.reports,'market_pool/'+bootstrap['campaign'])
    path=folder/(digest+'_identity_universe.parquet')
    if not path.exists():parquet_new(derived,path)
    else:
        import duckdb
        with duckdb.connect() as con:saved=con.execute('SELECT * FROM read_parquet(?,hive_partitioning=false)',[str(path)]).fetchdf()
        try:pd.testing.assert_frame_equal(saved,derived,check_dtype=False,check_exact=True)
        except AssertionError:raise ValueError('已存派生身份池内容不符') from None
    new_source={'pool_path':path.relative_to(settings.warehouse).as_posix(),'pool_sha256':sha256(path),
        'expected_rule':resolution['kind'],'original_source':source,'identity_resolution':resolution_reference}
    old_review=read_json_reference(settings,review_reference);facts=list(old_review['facts_used'])
    facts.append({'stock_code':ALIAS,'kind':'code_not_yet_effective','date':EFFECTIVE,
        'evidence_id':'official_identity:'+resolution['official_evidence']['sha256'],'source_url':OFFICIAL_URL})
    if resolution['kind']==TRANSITION_POLICY:
        facts.append({'stock_code':OLD,'kind':'code_retired','date':EFFECTIVE,
            'evidence_id':'official_identity:'+resolution['official_evidence']['sha256'],'source_url':OFFICIAL_URL})
    states={r['method']:read_reference(settings,r)[0] for r in state_references}
    extra,review=review_status_matrices(derived,states['get_suspended_list'],states['get_st_list'],facts,period=bootstrap['period'],allow_outside_key_differences=True)
    extra_path=folder/(digest+'_identity_status_difference.parquet')
    if not extra_path.exists():parquet_new(extra,extra_path)
    else:
        import duckdb
        with duckdb.connect() as con:saved=con.execute('SELECT * FROM read_parquet(?,hive_partitioning=false)',[str(extra_path)]).fetchdf()
        try:pd.testing.assert_frame_equal(saved,extra,check_dtype=False,check_exact=True)
        except AssertionError:raise ValueError('已存身份差异证据内容不符') from None
    review.update(source=new_source,classified_keys=file_reference(settings,extra_path),research_ready=False,
        original_review=review_reference,identity_resolution=resolution_reference,
        original_security_days=len(pool),absorbed_alias_security_days=len(pool)-len(derived))
    new_review=immutable_report(settings,'market_universe_review',review)
    reuse=[r for r in resolution['price_probes'] if r['params']['symbol']==[OLD]]
    return derived,new_source,file_reference(settings,new_review),reuse


def verify_alias(settings, bootstrap_ref, allow_http):
    from dataclasses import replace

    from .bulk_month import MonthProvider
    from .infra.locking import exclusive_file_lock
    from .lake import Lake
    from .market_month import DiscoverySession, make_market_price_plan
    from .market_period import month_bounds

    bootstrap=read_json_reference(settings,bootstrap_ref)
    discovery=DiscoverySession(settings,bootstrap,max_new_calls=0,authorize_new_requests=False).run()
    plan,_=make_market_price_plan(settings,bootstrap,discovery,settings.warehouse/bootstrap_ref['path'])
    parent=file_reference(settings,immutable_report(settings,'market_month_prices',plan))
    start,end=month_bounds(plan['period'])
    refs=[]
    scoped=replace(settings,catalog=settings.state/'selection_identity_probes.duckdb')
    with exclusive_file_lock(scoped.catalog.with_suffix('.lock')), Lake(scoped) as lake, MonthProvider(settings,plan,allow_http=allow_http) as provider:
        for code in (OLD,ALIAS):
            for method,fields in [('get_stock_daily',[]),('get_stock_daily_post',plan['post_fields'])]:
                params=dict(symbol=[code],start_date=start,end_date=end,st=True,indicator='',fields=fields)
                provider.approve(dict(method=method,params=params))
                record=lake.cached(method,params)
                if not record:
                    raw=provider.fetch(method,params)
                    record=lake.save_raw(method,params,raw,provider.meta,provider.sensitive_values)
                refs.append(dict(kind='lake',record=record,method=method,params=params))
    official=dict(path='reports/official_identity_evidence_460375370f6fb5f6148a8ae2c2eab607478dd81ba9d1bc433244073fd590371f.json',
                  sha256='ba11dd267f259280e72e1d18acf337f096d72450e683073c0e65f7ef1d30b575')
    resolution=make_resolution(settings,parent,official,refs)
    return file_reference(settings,immutable_report(settings,'selection_pilot_alias',resolution))
