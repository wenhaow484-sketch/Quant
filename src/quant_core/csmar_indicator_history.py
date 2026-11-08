"""按原信号键展开分期 CSMAR 指标，带可重放的事件状态、字段事实和来源行。"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from itertools import batched
import json
from pathlib import Path
import time
import uuid

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_library import IndicatorLibrary
from .csmar_indicator_pit import Unavailable
from .lake import json_new, parquet_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader

POLICY = PROJECT_ROOT / 'config/csmar_indicator_candidates_v2.json'
PANEL = 'csmar_indicator_history_v2'
KEYS = ['security_id', 'stock_code', 'trade_date', 'feature_available_at', 'earliest_decision_at',
        'stage', 'price_volume_valid']
DAY = timedelta(days=1)
GROSS = 'F053301B'


def rules():
    policy = read(POLICY)
    refs = read(PROJECT_ROOT / policy['catalog_release'])
    keys = read(PROJECT_ROOT / policy['key_release'])['dataset']
    return policy, refs, keys


def registered(settings):
    policy, refs, keys = rules()
    lib = IndicatorLibrary(settings)
    try:
        old = lib.reader.json(refs['acceptance'])
        if old['dependencies']['engine'] != lib.rules or old['dependencies']['catalog'] != refs['catalog']:
            raise ValueError('旧规则与原验收不一致')
        policy['terms'] = lib.policy['terms']
        lib.policy = policy
        lib.specs = {s['id']: s for s in policy['candidates']}
        for sid, spec in lib.specs.items():
            src = lib.catalog[sid]
            if len(src['source_definitions']) != 1 or not src['manual_refs'] or src['printed_types'] != [['N',20,6]]:
                raise ValueError('原始字典或手册与协议不一致：'+sid)
            if not set(spec['terms']) <= policy['terms'].keys():
                raise ValueError('unregistered financial input')
        deps = dict(protocol=sha256(POLICY), legacy_acceptance=refs['acceptance'], catalog=refs['catalog'],
                    keys=keys, legacy_engine=lib.rules, implementation=sha256(Path(__file__)))
        return lib, deps
    except BaseException:
        lib.__exit__(None,None,None)
        raise


def key_parts(reader, ref):
    months = reader.json(ref)['months']
    expected = list(pd.period_range('2021-01','2026-10',freq='M').astype(str))
    if sorted(months) != expected:
        raise ValueError('冻结70个月分区不完整')
    return {m: str(reader.file(months[m])) for m in expected}


def checkpoint(settings, reader, folder, deps, produce):
    """仅完整清单可复用；未发布的中断尝试留在独立子目录。"""
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / 'manifest.json'
    if manifest.exists():
        result = read(manifest)
        if result['dependencies'] != deps:
            raise ValueError('分区依赖冲突')
        for ref in result['outputs'].values():
            reader.file(ref)
        return result
    attempt = folder / uuid.uuid4().hex[:12]
    attempt.mkdir()
    start = time.monotonic()
    outputs, statistics = produce(attempt)
    statistics['seconds'] = round(time.monotonic()-start,3)
    result = dict(dependencies=deps, outputs={k:file_reference(settings,v) for k,v in outputs.items()},
                  statistics=statistics)
    json_new(manifest,result)
    return result


def available_boundaries(issuer, clock, start, end, age):
    """将信息切换点投影到下一次真实信号；历史期的修订也产生重算事件。"""
    boundaries = {start}
    if issuer is not None:
        boundaries.update([issuer.seen.date(), issuer.last.date()+DAY, issuer.lib.through+DAY])
        for period,(day,_,_) in issuer.public.items():
            boundaries.update((day+DAY, period+timedelta(days=age+1)))
        for rows in issuer.events.values():
            boundaries.update(r['event_day']+DAY for r in rows if r['event_day'])
        for k, rows in issuer.lib.official.items():
            if k.startswith(issuer.security+'/'):
                boundaries.update(date.fromisoformat(r['day'])+DAY for r in rows if r.get('day'))
    return sorted({clock[i] for day in boundaries if start<=day<=end
                   and (i:=bisect_left(clock,day))<len(clock) and clock[i]<=end})


def pack(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,default=str,separators=(',',':'))


def cached_terms(issuer, ledger):
    original = issuer.term
    change_days = {}
    for period,(first,_,_) in issuer.public.items():
        q = (period.month+2)//3
        official = issuer.lib.official.get(f'{issuer.security}/{period.year}q{q}',[])
        change_days[period] = sorted({first} | {r['event_day'] for r in issuer.events[period] if r['event_day']}
                                     | {date.fromisoformat(r['day']) for r in official if r.get('day')})
    cache = {}

    def term(name, period, stamp):
        # 日期精度为自然日；当日公告在次日零点才进入可见的版本集合。
        token = (name, period, bisect_left(change_days.get(period,()), stamp.date()))
        if token not in cache:
            try:
                value, reason = original(name,period,stamp), None
            except Unavailable as exc:
                value, reason = None, str(exc)
            cache[token] = value, reason
            detail = None if value is None else pack({k:v for k,v in value.items() if k!='final'})
            ledger.append((issuer.security,period,name,stamp.date(),reason,detail))
        value, reason = cache[token]
        if reason:
            raise Unavailable(reason)
        return value

    issuer.term = term


def evaluate(issuer,spec,stamp):
    fact = {}
    try:
        if issuer is None:
            raise Unavailable('ambiguous_or_absent_frozen_identity')
        issuer.feature(spec,stamp,fact)
    except Unavailable as exc:
        fact['reason'] = str(exc)
    return fact


def issuer_states(issuer, security, clock, bounds, specs, age):
    states, ledger, native = [], [], {}
    if issuer:
        cached_terms(issuer,ledger)
    old_gross = dict(next(s for s in specs if s['id'].endswith(GROSS)),denominator='nonzero')
    for day in available_boundaries(issuer,clock,*bounds,age):
        stamp = pd.Timestamp(day,tz='Asia/Shanghai')
        state = dict(security_id=security, starts=day, period=None, first_disclosure=None)
        for spec in specs:
            _,table,field = spec['id'].split('.')
            fact = evaluate(issuer,spec,stamp)
            if fact.get('period'):
                state.update(period=fact['period'],first_disclosure=fact['first_disclosure'])
                locator = fact.get('native_locator')
                if locator:
                    native[security,fact['period'],table] = locator['member'],locator['offset']
            state[field] = fact.get('value')
            state[field+'_status'] = fact.get('reason') or fact['calculation']
            state[field+'_day'] = fact.get('last_public_day')
        legacy = evaluate(issuer,old_gross,stamp)
        state['gross_v1'] = legacy.get('value')
        state['gross_v1_status'] = legacy.get('reason') or legacy['calculation']
        states.append(state)
    return states,ledger,[(*key,*value) for key,value in native.items()]


def make_shard(lib,ids,bounds,clock,directory,*,check=False):
    issuers = lib.issuers(ids,lib.policy['first_period'],'2026-09-30')
    specs = list(lib.specs.values())
    states, facts, native = [], [], []
    comparisons = 0
    for security in ids:
        issuer = issuers.get(security)
        batch, terms, locations = issuer_states(issuer,security,clock,bounds[security],specs,
                                                lib.policy['max_quarter_age_days'])
        states.extend(batch)
        facts.extend(terms)
        native.extend(locations)
    if check:
        # 独立逐证券日调用：实际跨季信号和逐键接口使用相同的候选与来源。
        reference = lib.issuers(ids,lib.policy['first_period'],'2026-09-30')
        by_id = defaultdict(list)
        for state in states:
            by_id[state['security_id']].append(state)
        for security in ids:
            rows = by_id[security]
            dates = [r['starts'] for r in rows]
            for day in clock:
                if not bounds[security][0]<=day<=bounds[security][1]:
                    continue
                state = rows[bisect_right(dates,day)-1]
                stamp = pd.Timestamp(str(day)+' 15:01',tz='Asia/Shanghai')
                for spec in specs:
                    col = spec['id'].split('.')[-1]
                    fact = evaluate(reference.get(security),spec,stamp)
                    if (fact.get('value'),fact.get('reason') or fact['calculation'],fact.get('last_public_day'),
                        fact.get('period')) != (state[col],state[col+'_status'],state[col+'_day'],state['period']):
                        raise ValueError(f'批量与逐键不一致 {security} {day} {col}')
                    comparisons += 1
    paths = {n:directory/(n+'.parquet') for n in ('states','terms','native')}
    parquet_new(pd.DataFrame(states),paths['states'])
    parquet_new(pd.DataFrame(facts,columns=['security_id','period','term','first_used','reason','detail']),paths['terms'])
    parquet_new(pd.DataFrame(native,columns=['security_id','period','table_name','member','offset']),paths['native'])
    return paths,dict(issuers=len(ids),states=len(states),terms=len(facts),native=len(native),comparisons=comparisons)


def materialize_month(con,path,state_paths,columns,out):
    con.read_parquet(str(path)).project(','.join(KEYS)).create_view('month_keys',replace=True)
    con.read_parquet(state_paths,union_by_name=True).create_view('event_states',replace=True)
    values = ','.join('s.'+f for f in columns)
    con.execute(f"""COPY (SELECT k.*,s.starts AS state_day,{values} FROM month_keys k
        ASOF LEFT JOIN event_states s ON k.security_id=s.security_id
        AND CAST(k.feature_available_at AS DATE)>=s.starts ORDER BY k.trade_date,k.stock_code,k.security_id)
        TO ? (FORMAT PARQUET,COMPRESSION ZSTD)""",[str(out)])
    con.read_parquet(str(out)).create_view('panel_month',replace=True)
    result = con.execute("""SELECT count(*),count(DISTINCT(security_id,trade_date)),
        count(*) FILTER(WHERE state_day IS NULL OR feature_available_at>=earliest_decision_at),
        count(*) FILTER(WHERE strftime(feature_available_at,'%H:%M:%S')!='15:01:00')
        FROM panel_month""").fetchall()[0]
    difference = con.execute("""SELECT count(*) FROM ((SELECT * FROM month_keys EXCEPT ALL
        SELECT """+','.join(KEYS)+""" FROM panel_month) UNION ALL (SELECT """+','.join(KEYS)+"""
        FROM panel_month EXCEPT ALL SELECT * FROM month_keys))""").fetchall()[0][0]
    if result[0]!=result[1] or any(result[2:]) or difference:
        raise ValueError(f'候选键、时钟或状态不完整 {result} {difference}')
    return {'panel':out},dict(rows=result[0])


def build(settings,*,pilot=False):
    started = time.monotonic()
    lib,deps = registered(settings)
    with lib, exclusive_file_lock(settings.state/(PANEL+'.lock')):
        con, reader = lib.con,lib.reader
        con.execute("SET TimeZone='Asia/Shanghai'")
        parts = key_parts(reader,deps['keys'])
        key = fingerprint(deps)
        folder = settings.mart/PANEL/key
        folder.mkdir(parents=True,exist_ok=True)
        con.read_parquet(list(parts.values())).project(','.join(KEYS)).create_view('all_keys')
        clock = [r[0] for r in con.execute('SELECT DISTINCT trade_date::DATE FROM all_keys ORDER BY 1').fetchall()]
        bounds = {s:(a,b) for s,a,b in con.execute("""SELECT security_id,min(trade_date)::DATE,
            max(trade_date)::DATE FROM all_keys GROUP BY 1 ORDER BY 1""").fetchall()}
        def trial(location):
            days = [d for d in clock if date(2024,4,1)<=d<=date(2024,5,10)]
            ids = [s for s in read(PROJECT_ROOT/lib.policy['terms_from'])['case_ids'] if s in bounds]
            if len(ids)<6:
                raise ValueError('缺少跨季核对身份')
            return make_shard(lib,ids,{s:(days[0],days[-1]) for s in ids},days,location,check=True)
        check = checkpoint(settings,reader,folder/'pilot',dict(batch=key,mode='cross_quarter'),trial)
        if pilot:
            return folder/'pilot'/'manifest.json'
        result = folder/'manifest.json'
        cols = [k.split('.')[-1] for k in lib.specs]
        shards = []
        for index,ids in enumerate(batched(bounds,100)):
            dest = folder/'shards'/f'{index:03d}'
            checkpoint(settings,reader,dest,dict(batch=key,securities=fingerprint(list(ids))),
                       lambda loc:make_shard(lib,ids,bounds,clock,loc))
            shards.append(file_reference(settings,dest/'manifest.json'))
            if index%5==0:
                print(f'证券分片 {index+1}/{(len(bounds)+99)//100}',flush=True)
        state_paths = [str(reader.file(reader.json(r)['outputs']['states'])) for r in shards]
        months = {}
        for month,path in parts.items():
            dest = folder/'months'/month
            meta = checkpoint(settings,reader,dest,dict(batch=key,month=month,shards=fingerprint(shards)),
                              lambda loc:materialize_month(con,path,state_paths,cols,loc/'panel.parquet'))
            months[month] = file_reference(settings,dest/'manifest.json')
        if not result.exists():
            json_new(result,dict(kind=PANEL,dependencies=deps,id=key,months=months,shards=shards,columns=cols,
                                 pilot=file_reference(settings,folder/'pilot'/'manifest.json'),time=utc_now(),
                                 pilot_comparisons=check['statistics']['comparisons'],
                                 signal_days=len(clock),identities=len(bounds),seconds=time.monotonic()-started))
        elif read(result)['months']!=months or read(result)['shards']!=shards:
            raise ValueError('已有发布与重放冲突')
        return result
