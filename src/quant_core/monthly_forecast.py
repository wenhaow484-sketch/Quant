"""六月实测形状外推；发现请求与未发现股票池的假设分开标记。"""
import json
import math
from .bulk_tasks import POST_OPEN_VERIFIED_BATCH

from .config import within_root
from .infra.hashing import sha256
from .infra.artifacts import read_json_reference
from .market_month import discovery_cache_map


def june_measurements(settings,reference):
    quality=read_json_reference(settings,reference['quality'])
    manifest=read_json_reference(settings,reference['manifest'])
    profiles={}
    for item in quality['inputs']:
        path=within_root(settings.warehouse,item['manifest_path'])
        if sha256(path)!=item['manifest_sha256']:raise ValueError('六月来源Raw清单不符')
        meta=json.loads(path.read_text(encoding='utf-8'))
        method=meta['method'];metrics=meta['provider'].get('network_metrics',{})
        profile=profiles.setdefault(method,{'rows':0,'response_body_bytes':0,'raw_parquet_bytes':0,'sdk_seconds':0.,'measured_http_rows':0})
        rows=meta['frame']['rows'];profile['rows']+=rows
        profile['raw_parquet_bytes']+=within_root(settings.warehouse,meta['parquet_path']).stat().st_size
        if metrics.get('response_body_bytes') is not None:
            profile['response_body_bytes']+=metrics['response_body_bytes'];profile['measured_http_rows']+=rows
            profile['sdk_seconds']+=metrics.get('sdk_elapsed_seconds',0.)
    root=within_root(settings.warehouse,reference['root'])
    core_bytes=sum(within_root(root,f['path']).stat().st_size for f in manifest['files'])
    return {'source':reference,'period':quality['period'],'stocks':quality['historical_stock_count'],
        'security_days':quality['expected_security_days'],'sessions':len(quality['daily_coverage']),
        'profiles':profiles,'core_parquet_bytes':core_bytes,'body_measurement':'HTTP_body_before_decompression_not_supplier_billing'}


def forecast_month(plan,measurements,*,stock_estimate=None):
    sessions=None if plan['calendar'] is None else len(plan['calendar'])
    if sessions is None:return {'status':'PENDING_CALENDAR','normal_requests_exact':False,'stock_pool_status':'NOT_DISCOVERED'}
    stocks=stock_estimate or measurements['stocks'];size=plan['batch_size']
    cache_symbols={m:set() for m in ('get_stock_daily','get_stock_daily_post')}
    for ref in plan['caches'].get('prices',[]):cache_symbols[ref['method']].update(ref['params']['symbol'])
    normal_discovery=sum(t['task_id'] not in discovery_cache_map(plan)
                         for t in plan['discovery_tasks'])
    sizes={method:(min(size,POST_OPEN_VERIFIED_BATCH) if method=='get_stock_daily_post' and plan.get('post_fields') else size) for method in cache_symbols}
    call_counts={method:math.ceil(max(0,stocks-len(codes))/sizes[method]) for method,codes in cache_symbols.items()}
    def controls(count,post_calls):
        return 1+math.ceil(min(count,max(1,post_calls)*10+40)/POST_OPEN_VERIFIED_BATCH) if plan.get('post_fields') else 2
    validation=controls(stocks,call_counts['get_stock_daily_post'])
    normal=normal_discovery+sum(call_counts.values())+validation
    full_keys=round(stocks*sessions*measurements['security_days']/(measurements['stocks']*measurements['sessions']))
    price_http=raw=0
    for method,codes in cache_symbols.items():
        profile=measurements['profiles'][method]
        checks=min(stocks,max(1,call_counts[method])*10+40)*sessions
        keys=max(0,full_keys-len(codes)*sessions)+checks
        extension_factor=1.5 if method=='get_stock_daily_post' and plan.get('post_fields') else 1.
        price_http+=round(keys*profile['response_body_bytes']/profile['measured_http_rows']*extension_factor)
        raw+=round(keys*profile['raw_parquet_bytes']/profile['rows']*extension_factor)
    state_http=state_raw=0
    for method in ('get_suspended_list','get_st_list'):
        if any(r['method']==method for r in plan['caches'].get('states',[])):continue
        profile=measurements['profiles'][method]
        state_keys=profile['rows']*sessions/measurements['sessions']
        state_http+=round(state_keys*profile['response_body_bytes']/profile['measured_http_rows'])
        state_raw+=round(state_keys*profile['raw_parquet_bytes']/profile['rows'])
    trade_keys=stocks*sessions
    # 原T响应没有统一网络计量，不能伪称为实测；按32字节/键另列假设。
    trade_http=trade_keys*32
    trade_raw=trade_keys*12
    core=round(full_keys*measurements['core_parquet_bytes']/measurements['security_days'])
    request_estimate=normal*13000
    return {'status':'PRE_DISCOVERY_ESTIMATE','period':plan['period'],'market_sessions_verified':sessions,
        'batch_size':size,'batch_size_by_method':sizes,'stock_pool_status':'NOT_DISCOVERED','stock_union_assumption':stocks,
        'security_days_estimate':full_keys,'cached_price_code_counts':{k:len(v) for k,v in cache_symbols.items()},
        'new_discovery_calls_exact':normal_discovery,'body_calls_estimate':call_counts,'independent_checks':validation,
        'normal_new_business_calls_estimate':normal,'campaign_budget':plan['budget'],
        'failure_split_and_retry_reserve_estimate':max(0,plan['budget']-normal),'budget_enforced':False,
        'http_body_bytes_estimate':price_http+state_http+trade_http+request_estimate,
        'raw_parquet_bytes_estimate':raw+state_raw+trade_raw,'core_parquet_bytes_estimate':core,
        'catalog_and_metadata_bytes_assumption':8*1024*1024,
        'disk_total_bytes_estimate':raw+state_raw+trade_raw+core+8*1024*1024,
        'basis':{'price_and_state_response_and_raw':'June_measured_bytes_per_row_scaled',
            'core':'June_measured_Core_bytes_per_security_day_scaled',
            'trade_response':'assumption_32_bytes_per_key_no_original_HTTP_measurement',
            'trade_raw':'assumption_12_bytes_per_key','request_body':'assumption_13000_bytes_per_call',
            'pool':'June_count_projection_not_actual_May_or_July_pool',
            'cache_credit':'conditional_on_raw_matching_new_month_pool_no_false_membership_inference'},
        'open_field_traffic_multiplier_assumption':1.5 if plan.get('post_fields') else 1.,
        'stock_count_sensitivity':{str(n):normal_discovery+controls(n,math.ceil(max(0,n-len(cache_symbols['get_stock_daily_post']))/sizes['get_stock_daily_post']))+sum(math.ceil(max(0,n-len(v))/sizes[k]) for k,v in cache_symbols.items())
                                   for n in (4800,5028,5400)},
        'supplier_billing_verified':False,'execution_authorized':False}
