"""只读重放容量证据并计算条件预算；报告不执行计划或发布研究数据。"""
import json
import math
from statistics import mean

import duckdb
import pandas as pd

from .bulk_capacity import (CAPACITY_CAMPAIGN, PRICE_METHODS, capacity_settings,
                            expected_for, load_batch_policy, load_capacity_pool)
from .bulk_quality import validate_response
from .bulk_tasks import TaskStore, bulk_settings, monthly_quote_tasks
from .lake import Lake, request_key
from .research_dataset import is_shsz_ashare


def _average(rows, key):
    values = [r[key] for r in rows if r.get(key) is not None]
    return mean(values) if values else None


def collect_capacity_evidence(settings):
    pool,source = load_capacity_pool(settings)
    with duckdb.connect(str(capacity_settings(settings).catalog),read_only=True) as con:
        plan = json.loads(con.execute('SELECT plan_json FROM capacity_campaigns WHERE campaign=?',[CAPACITY_CAMPAIGN]).fetchone()[0])
        if plan['source']!=source:
            raise ValueError('当前发布已改变，不能混用新的历史分母解释冻结试验')
        store = object.__new__(TaskStore)
        store.con,store.campaign = con,CAPACITY_CAMPAIGN
        tasks = store.tasks()
        checks = {name:json.loads(value) for name,value in con.execute('SELECT check_id,detail_json FROM capacity_checks').fetchall()}
        attempts = con.execute('SELECT task_id,status,elapsed_seconds,category FROM api_attempts WHERE campaign=?',[CAPACITY_CAMPAIGN]).fetchall()
        times = {identifier:seconds for identifier,status,seconds,category in attempts if status=='SAVED'}
        reader = object.__new__(Lake)
        reader.settings,reader.con = settings,con
        observations = []
        for task in tasks:
            if not task['raw_batch_id']:
                continue
            row = con.execute('SELECT * FROM raw_batches WHERE batch_id=?',[task['raw_batch_id']]).fetchone()
            frame,meta = reader.read_raw(reader._record(row))
            if request_key(meta['method'],meta['params'])!=request_key(task['method'],task['params']):
                raise ValueError('容量Raw身份不符')
            expected = expected_for(task,pool)
            quality = validate_response(task['method'],task['params'],expected,frame)
            if task['status']=='COMPLETED' and not quality['pass']:
                raise ValueError('已完成容量任务读回失败')
            metrics = meta['provider'].get('network_metrics',{})
            actual = (set(zip(frame.symbol,pd.to_datetime(frame.date.astype(str),format='mixed').dt.strftime('%Y%m%d')))
                      if {'symbol','date'}.issubset(frame) else set())
            target = set(map(tuple,expected['keys']))
            base = {'task_id':task['task_id'],'method':task['method'],'params':task['params'],'revision':task['revision'],
                    'task_status':task['status'],'attempts':task['attempts'],'rows':len(frame),
                    'unique_keys':len(actual),'columns':list(frame),'symbols_returned':int(frame.symbol.nunique()) if 'symbol' in frame else 0,
                    'requested_symbols':len(task['params'].get('symbol',[])),
                    'dates_returned':int(frame.date.nunique()) if 'date' in frame else 0,'expected_security_days':len(target),
                    'missing_expected_keys':len(target-actual),
                    'coverage_of_expected_keys':len(target & actual)/len(target) if target else None,
                    'request_body_bytes':metrics.get('request_body_bytes'),
                    'response_body_bytes':metrics.get('response_body_bytes'),
                    'sdk_elapsed_seconds':metrics.get('sdk_elapsed_seconds'),
                    'sdk_and_raw_save_seconds':times.get(task['task_id']),
                    'response_formats':[{'content_type':m.get('content_type'),'content_encoding':m.get('content_encoding')} for m in metrics.get('responses',[])],
                    'raw_parquet_bytes':reader.path(meta['parquet_path']).stat().st_size,
                    'manifest_bytes':reader.path(reader._record(row)['manifest_path']).stat().st_size,
                    'raw_batch_id':meta['batch_id'],'observed_at':meta['fetched_at'],
                    'outside_shsz_scope_rows':int((~frame.symbol.map(is_shsz_ashare)).sum()) if 'symbol' in frame else None,'reused_prior_raw':task['attempts']==0}
            for field in ('is_suspended','is_st'):
                if field in frame:
                    base['true_rows']=int(frame[field].eq(True).sum())
                    base['false_rows']=int(frame[field].eq(False).sum())
                    base['null_rows']=int(frame[field].isna().sum())
                    candidate = set(zip(pool.stock_code,pool.trade_date.dt.strftime('%Y%m%d')))
                    base['outside_historical_candidate_keys']=len(actual-candidate)
            observations.append(base)
        budget = store.budget()
    by_id = {o['task_id']:o for o in observations}
    stages = []
    for stage in plan['stages']:
        for check in stage['checks']:
            item = by_id.get(check['whole'])
            if item is None:
                continue
            stages.append({'size':stage['size'],'method':check['method'],
                **{k:item[k] for k in ('rows','expected_security_days','missing_expected_keys','coverage_of_expected_keys',
                    'request_body_bytes','response_body_bytes','sdk_elapsed_seconds','sdk_and_raw_save_seconds','raw_parquet_bytes','columns')},
                'split_check':checks.get('stage:'+str(stage['size'])+':'+check['method'])})
    maximum = max((stage['size'] for stage in plan['stages'] if all(
        checks.get('stage:'+str(stage['size'])+':'+method,{}).get('pass') and
        checks.get('stage:'+str(stage['size'])+':'+method,{}).get('direct_request_passed') for method in PRICE_METHODS)),default=0)
    market = []
    for item in plan['market']:
        observation = by_id.get(item['task_id'])
        if observation:
            market.append({'role':item['role'],**observation})
    controls = None
    if (settings.state/'api_control.duckdb').exists():
        with duckdb.connect(str(settings.state/'api_control.duckdb'),read_only=True) as con:
            values = con.execute('SELECT kind,count(*),sum(request_bytes),sum(response_bytes),sum(CASE WHEN finished THEN 0 ELSE reserved_bytes END) FROM network_attempts GROUP BY kind').fetchall()
            starts = [r[0] for r in con.execute('SELECT started_at FROM network_attempts ORDER BY started_at').fetchall()]
            controls = {'transfers':[dict(zip(['kind','count','request_body_bytes','response_body_bytes','unfinished_reserved_bytes'],v)) for v in values],
                        'minimum_start_interval_seconds':min((b-a for a,b in zip(starts,starts[1:])),default=None),
                        'maximum_observed_rolling_minute_calls':max((sum(t-60<s<=t for s in starts) for t in starts),default=0)}
    report = {'campaign':CAPACITY_CAMPAIGN,'budget':budget,'used_business_calls':len(attempts),
        'saved_business_responses':sum(status=='SAVED' for _,status,_,_ in attempts),
        'failed_attempts':sum(status=='ERROR' for _,status,_,_ in attempts),
        'attempts_with_unknown_outcome':sum(status not in ('SAVED','ERROR') for _,status,_,_ in attempts),
        'success_rate_observed':sum(status=='SAVED' for _,status,_,_ in attempts)/len(attempts) if attempts else None,
        'remaining_business_budget':budget-len(attempts),'maximum_complete_batch_tested':maximum,
        'largest_batch_repeated_consistently':all(checks.get('repeat:'+m,{}).get('pass') for m in PRICE_METHODS),
        'source':source,'plan_fingerprint':plan['fingerprint'],'checks':checks,'stages':stages,'market':market,
        'observations':observations,'network_control':controls,
        'research_ready':False,'full_month_price_requests_executed':0,
        'byte_scope':'HTTP_body_before_decompression_excludes_headers_TCP_and_unverified_supplier_billing',
        'limitations':['June_2023_only','snapshot_candidate_denominator_not_universal_market_proof',
                       '1000_not_a_server_maximum','rate_ceiling_not_a_throughput_load_test',
                       'unfiltered_false_observations_do_not_prove_listing_or_lifecycle']}
    report['forecast'],report['optimized_month_plan'] = forecast_capacity(pool,plan,report,settings)
    return report


def forecast_capacity(pool,plan,report,settings):
    verified_batch = report['maximum_complete_batch_tested']
    if not verified_batch:
        return {'status':'no_complete_batch_verified'},None
    policy = load_batch_policy(settings)
    batch = min(verified_batch,policy.size_for_sessions(int(pool.trade_date.nunique())))
    observations = report['observations']
    price_profiles = {method:[o for o in observations if o['method']==method and o['requested_symbols']==verified_batch and o['attempts']>0 and o['task_status']=='COMPLETED'] for method in PRICE_METHODS}
    measures = {}
    for method,items in price_profiles.items():
        rows = sum(o['rows'] for o in items)
        measures[method] = {'response_body_bytes_per_row':sum(o['response_body_bytes'] for o in items)/rows,
            'raw_parquet_bytes_per_row':sum(o['raw_parquet_bytes'] for o in items)/rows,
            'request_body_bytes_per_call':_average(items,'request_body_bytes'),
            'sdk_and_raw_save_seconds_per_row':sum(o['sdk_and_raw_save_seconds'] for o in items)/rows,
            'sdk_seconds_per_row':sum(o['sdk_elapsed_seconds'] for o in items)/rows,
            'manifest_bytes_per_call':_average(items,'manifest_bytes')}
    unfiltered = {o['method']:o for o in report['market'] if o['role']=='market_unfiltered'}
    status_complete = all(method in unfiltered and unfiltered[method]['missing_expected_keys']==0 and
        unfiltered[method]['false_rows']>0 and unfiltered[method]['null_rows']==0 and
        report['checks'].get('market_vs_explicit:'+method,{}).get('pass') and
        report['checks'].get('true_vs_unfiltered:'+method,{}).get('pass') for method in ('get_suspended_list','get_st_list'))
    cached_sets = [{s for o in observations if o['method']==method and o['task_status']=='COMPLETED' and o['params'].get('start_date')=='20230601' and o['params'].get('end_date')=='20230630' for s in o['params'].get('symbol',[])} for method in PRICE_METHODS]
    cached = set.intersection(*cached_sets)
    remaining = pool.loc[~pool.stock_code.isin(cached)]
    codes = sorted(set(pool.stock_code));left = sorted(set(remaining.stock_code))
    tasks = []
    for method in PRICE_METHODS:
        tasks.extend(monthly_quote_tasks(remaining,sorted(pool.trade_date.unique()),batch_size=batch,
            start='20230601',end='20230630',method=method,batch_policy=policy,expected_context=plan['source']))
    month_price_calls = 2*math.ceil(len(codes)/batch)
    month_status_calls = 2 if status_complete else 2*math.ceil(len(codes)/batch)
    status_bytes = sum(o['response_body_bytes'] for o in unfiltered.values()) if status_complete else None
    month_wire = len(pool)*sum(m['response_body_bytes_per_row'] for m in measures.values()) + math.ceil(len(codes)/batch)*sum(m['request_body_bytes_per_call'] for m in measures.values())
    month_raw = len(pool)*sum(m['raw_parquet_bytes_per_row'] for m in measures.values())
    if status_complete:
        month_wire += sum(o['response_body_bytes']+o['request_body_bytes'] for o in unfiltered.values())
        month_raw += sum(o['raw_parquet_bytes'] for o in unfiltered.values())
    month_base_seconds = len(pool)*sum(m['sdk_and_raw_save_seconds_per_row'] for m in measures.values())
    if status_complete:
        month_base_seconds += sum(o['sdk_and_raw_save_seconds'] for o in unfiltered.values())
    extra_status = 0
    if not status_complete:
        for method in ('get_suspended_list','get_st_list'):
            explicit_cached = {s for o in observations if o['method']==method and o['task_status']=='COMPLETED' and
                               o['params'].get('start_date')=='20230601' and o['params'].get('end_date')=='20230630' and
                               'is_suspended' not in o['params'] and 'is_st' not in o['params']
                               for s in o['params'].get('symbol',[])}
            extra_status += math.ceil(len(set(codes)-explicit_cached)/batch)
    june_calls = len(tasks)+extra_status
    optimized = {'period':'2023-06','batch_size':batch,'historical_stock_count':len(codes),
        'cached_price_symbols':sorted(cached),'remaining_price_symbols':left,
        'new_price_calls':len(tasks),'new_status_calls':extra_status,
        'new_base_business_calls':june_calls,'suggested_new_anchor_calls':2,
        'new_with_two_anchors':june_calls+2,'suggested_authorized_ceiling_with_retries':math.ceil((june_calls+2)*1.1),
        'price_tasks':tasks,'source':plan['source'],'input_capacity_campaign':CAPACITY_CAMPAIGN,
        'state_inputs_reusable':status_complete,'execution_authorized':False,'research_ready':False}
    prior_t_seconds = 1.
    if bulk_settings(settings).catalog.is_file():
        with duckdb.connect(str(bulk_settings(settings).catalog),read_only=True) as con:
            value = con.execute("SELECT avg(elapsed_seconds) FROM api_attempts JOIN download_tasks USING(campaign,task_id) WHERE method='get_trade_list' AND api_attempts.status='SAVED'").fetchone()[0]
            if value is not None:prior_t_seconds=float(value)
    historical = []
    for monthly_codes,sessions,session_ceiling in [(4500,1400,20),(5500,1500,23)]:
        months = 70
        history_batch = min(verified_batch,policy.size_for_sessions(session_ceiling))
        price_calls = 2*months*math.ceil(monthly_codes/history_batch)
        status_calls = 2*months if status_complete else 2*months*math.ceil(monthly_codes/batch)
        trade_list_calls = math.ceil(sessions/3)
        anchors,calendar_calls = 2*months,6
        total = price_calls+status_calls+trade_list_calls+anchors+calendar_calls
        security_days = monthly_codes*sessions
        wire = security_days*sum(m['response_body_bytes_per_row'] for m in measures.values())
        wire += (price_calls/2)*sum(m['request_body_bytes_per_call'] for m in measures.values())
        raw = security_days*sum(m['raw_parquet_bytes_per_row'] for m in measures.values())
        processing = security_days*sum(m['sdk_and_raw_save_seconds_per_row'] for m in measures.values())
        if status_complete:
            scale = security_days/len(pool)
            wire += sum(o['response_body_bytes']+o['request_body_bytes'] for o in unfiltered.values())*scale
            raw += sum(o['raw_parquet_bytes'] for o in unfiltered.values())*scale
            processing += sum(o['sdk_and_raw_save_seconds'] for o in unfiltered.values())*scale
        # T/S锚点和日历流量未本轮测量，按已有Raw/响应形状预留，不能写成实测。
        discovery_wire_scenario = trade_list_calls*50_000 + anchors*10_000 + calendar_calls*100_000
        processing += trade_list_calls*prior_t_seconds + (anchors+calendar_calls)*1.
        lower = max(total*.5,processing)
        historical.append({'months_assumed':months,'monthly_codes_assumed':monthly_codes,'sessions_assumed':sessions,
            'monthly_session_ceiling_assumed':session_ceiling,'minimum_batch_under_calendar_envelope':history_batch,
            'security_days_assumed':security_days,'price_calls':price_calls,'status_calls':status_calls,
            'trade_list_calls_at_verified_three_dates':trade_list_calls,'additional_anchor_calls':anchors,'calendar_calls':calendar_calls,
            'base_business_calls':total,'with_ten_percent_request_reserve':math.ceil(total*1.1),
            'measured_shapes_scaled_wire_bytes':round(wire),'unmeasured_discovery_wire_reserve_bytes':discovery_wire_scenario,
            'wire_bytes_planning_total':round((wire+discovery_wire_scenario)*1.1) if status_complete else None,
            'raw_parquet_bytes_scaled':round(raw) if status_complete else None,
            'raw_plus_outputs_metadata_single_version_bytes_scenario':[round(raw*2),round(raw*4)] if status_complete else None,
            'serial_sdk_and_save_seconds_lower_model':round(lower),
            'wall_seconds_with_quality_validation_scenario':[round(lower*1.5),round(lower*3)],
            'minimum_client_quota_days_scenario':math.ceil((wire+discovery_wire_scenario)*1.1/3_900_000_000) if status_complete else None})
    forecast = {'forecast_policy_version':'calendar_envelope_20000_v1','measured_largest_batch_profiles':measures,'market_unfiltered_explicit_status_complete_for_june_candidates':status_complete,
        'june_without_capacity_cache':{'price_calls':month_price_calls,'status_calls':month_status_calls,
            'base_business_calls':month_price_calls+month_status_calls,'wire_body_bytes_scaled':round(month_wire) if status_complete else None,
            'raw_parquet_bytes_scaled':round(month_raw) if status_complete else None,'sdk_and_raw_save_seconds_scaled':month_base_seconds if status_complete else None,
            'scope':'June_raw_prices_and_status_only_excludes_new_T_calendar_extra_anchors_and_retry'},
        'june_after_verified_cache':{k:v for k,v in optimized.items() if k not in ('price_tasks','cached_price_symbols','remaining_price_symbols','source')},
        'historical_202101_through_202610_scenarios':historical,
        'assumptions':['70_months_including_partial_October_not_future_November_December',
            'use_20000_verified_security_day_envelope_not_assumed_server_row_limit',
            'exact_completed_sessions_need_authorized_2021_2026_calendar',
            'historical_monthly_pools_must_be_discovered_not_current_membership_backfill',
            'June_compression_and_row_shape_extrapolated_not_measured_other_years',
            'status_response_outside_candidate_rows_scale_as_in_June_not_confirmed_for_all_history',
            'time_model_excludes_human_pauses_and_uses_1.5_to_3x_validation_overhead_scenario',
            'first_feature_warmup_and_future_label_tail_outside_requested_period_need_separate_budget']}
    return forecast,optimized
