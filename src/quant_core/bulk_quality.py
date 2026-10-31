"""任务范围与预期业务键校验；遗漏单列，不推断停牌或退市。"""
import numpy as np
import pandas as pd


def validate_response(method, params, expected, frame):
    findings = []
    def issue(check, count, severity='ERROR'):
        if count: findings.append({'check':check,'count':int(count),'severity':severity})
    result = {'pass':False,'rows':len(frame),'findings':findings,'missing_keys':[],
              'truncation_assessment':'not_established'}
    keys = ['symbol','date']
    required = set(keys)
    if method=='get_stock_daily': required.update(['open','high','low','close','volume','amount','pre_close','trade_status','limit_up','limit_down'])
    if method=='get_stock_daily_post':
        required.add('close')
        if 'open' in (params.get('fields') or []):required.add('open')
    if method=='get_suspended_list': required.add('is_suspended')
    if method=='get_st_list': required.add('is_st')
    missing = required-set(frame)
    issue('missing_columns',len(missing))
    if missing:return result
    clean=frame.copy()
    text=clean.date.astype(str)
    valid_dates=text.str.fullmatch(r'(?:\d{8}|\d{4}-\d{2}-\d{2})')
    dates=pd.to_datetime(text.where(valid_dates),format='mixed',errors='coerce')
    issue('invalid_date',dates.isna().sum())
    issue('invalid_symbol',(~clean.symbol.astype('string').str.fullmatch(r'\d{6}\.(?:SH|SZ|BJ)').fillna(False)).sum())
    compact=dates.dt.strftime('%Y%m%d')
    # 两种已接受日期写法代表同一业务日，不能以原始字符串差异绕过冲突检查。
    clean['date']=compact
    symbols=params.get('symbol');symbols=[symbols] if isinstance(symbols,str) else symbols
    if symbols: issue('unexpected_symbol',(~clean.symbol.isin(symbols)).sum())
    if params.get('date'):
        requested=params['date'];requested=[requested] if isinstance(requested,str) else requested
        issue('out_of_request_dates',(~compact.isin(requested)).sum())
    if params.get('start_date'):issue('before_requested_start',dates.lt(pd.Timestamp(params['start_date'])).sum())
    if params.get('end_date'):issue('after_requested_end',dates.gt(pd.Timestamp(params['end_date'])).sum())
    issue('exact_duplicate_rows',len(clean)-len(clean.drop_duplicates()),'WARN')
    distinct=clean.drop_duplicates()
    issue('conflicting_business_keys',distinct.duplicated(keys,keep=False).sum())
    numeric_fields=['open','high','low','close','volume','amount','pre_close'] if method=='get_stock_daily' else (['close'] if method=='get_stock_daily_post' else [])
    if method=='get_stock_daily_post' and 'open' in required:numeric_fields+=['open']
    for col in numeric_fields:
        values=pd.to_numeric(clean[col],errors='coerce').to_numpy(dtype=float,na_value=np.nan)
        issue('nonfinite:'+col,(~np.isfinite(values)).sum())
        issue('negative:'+col,(values<0).sum())
        if col in ('open','high','low','close'):issue('nonpositive:'+col,(values<=0).sum())
    if method=='get_stock_daily':
        p=clean[['open','high','low','close']].apply(pd.to_numeric,errors='coerce')
        issue('invalid_ohlc',((p.high<p[['open','low','close']].max(axis=1))|(p.low>p[['open','high','close']].min(axis=1))).sum())
        issue('missing_trade_status',clean.trade_status.isna().sum())
        issue('unknown_trade_status',(~clean.trade_status.astype(str).isin(['0','1'])).sum())
    for col in ('is_suspended','is_st'):
        if col in required:
            issue('invalid_boolean:'+col,(~clean[col].map(lambda x:isinstance(x,(bool,np.bool_)))).sum())
            if params.get(col) is not None:
                issue('status_filter_mismatch:'+col,clean[col].ne(params[col]).fillna(True).sum())
    actual=set(zip(clean.symbol,compact))
    missing_keys=set(map(tuple,expected.get('keys',[])))-actual
    result['missing_keys']=[list(k) for k in sorted(missing_keys)]
    issue('missing_expected_keys_unexplained',len(missing_keys))
    issue('missing_requested_date_groups',len(set(expected.get('dates',[]))-set(compact.dropna())))
    if expected.get('keys') or expected.get('dates'):
        result['truncation_assessment']='unexplained_missing_keys' if missing_keys or any(f['check']=='missing_requested_date_groups' for f in findings) else 'no_truncation_observed_in_expected_keys'
    result['pass']=not any(f['severity']=='ERROR' for f in findings)
    return result
