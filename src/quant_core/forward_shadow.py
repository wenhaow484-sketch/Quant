"""Immutable prospective intents, independent market receipts and simulated settlement."""
from contextlib import ExitStack

import duckdb
import pandas as pd

from .backtest_contract import BacktestContract
from .csmar_indicator_study import block_mean
from .forward_campaign import close_available, opening, registered
from .forward_finance_inputs import finance_root
from .forward_inputs import ReceiptSource
from .forward_shadow_account import empty_accounts, entry_orders, exit_orders, settle_accounts
from .forward_shadow_market import MarketReceipts
from .forward_shadow_release import frozen_function, release
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .prediction_archive import MissedDecision, actual_now, aware
from .infra.publication import PublicationReader
from .reference_quality import read_raw
from .research_cache import calendar_from_cache


METHODS = ('XGBoost', 'Ridge', 'IdentityHash')
STAMP_POLICY = dict(sell_rate=.0005, buy_rate=0., effective_from='2023-08-28', checked_on='2026-11-18',
    source='https://fgk.chinatax.gov.cn/zcfgk/c102416/c5211343/content.html')
SOURCE_FILES = ('forward_shadow', 'forward_shadow_account', 'forward_shadow_market', 'top4_portfolio',
                'backtest_contract', 'forward_inputs', 'post_open_core', 'forward_campaign', 'normalize',
                'forward_shadow_release')


def execution_policy():
    from pathlib import Path
    return dict(kind='five_factor_shadow_execution_v1', stamp=STAMP_POLICY,
                source_hashes={key:sha256(Path(__file__).with_name(key+'.py')) for key in SOURCE_FILES},
                risk='due_exit_before_open_retry_daily', tail='mark_existing_until_flat',
                primary_pairs=[['XGBoost','IdentityHash'],['XGBoost','Ridge']],
                block_lengths=[21,42], seed=20261103, repeats=4000)


def publish(path, event, deadline=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    def check():
        if deadline is not None and aware(actual_now()) >= deadline:
            raise MissedDecision('shadow_intent_missed_open')
    json_new(path, dict(**event, recorded_at=actual_now().isoformat()), before_publish=check)


def ranks(reader, event, day, signal, registration, maximum):
    if (event['registration'] != registration or event['session'] != dict(decision=day, signal=signal)
            or not close_available(signal) <= aware(event['generated_at']) < opening(day)):
        raise ValueError('shadow_score_binding_invalid')
    with duckdb.connect() as con:
        frame = con.read_parquet(str(reader.file(event['rankings']))).df()
    if (len(frame) != event['candidates'] or frame.security_id.duplicated().any()
            or frame.stock_code.duplicated().any() or not frame.trade_date.eq(pd.Timestamp(signal)).all()):
        raise ValueError('shadow_score_population_invalid')
    result = {}
    for name in METHODS:
        col = name+'_rank'
        if set(frame[col]) != set(range(1,len(frame)+1)):
            raise ValueError('shadow_score_rank_invalid')
        selected = frame.nsmallest(maximum,col)
        result[name] = list(selected[[col,'security_id','stock_code']].itertuples(index=False,name=None))
    return result


def extend_calendar(settings, reader, calendar, root, provider, now):
    while now >= close_available(calendar[-1]):
        year = calendar[-1].year + 1
        path = root/'calendar'/f'{year}.json'
        if not path.exists():
            params = dict(start_date=f'{year}0101', end_date=f'{year}1231', exchange='SH')
            record = provider().fetch([('get_trade_cal',params)])[0]
            raw, meta = read_raw(reader, record)
            if meta['method'] != 'get_trade_cal' or meta['params'] != params:
                raise ValueError('shadow_calendar_receipt_mismatch')
            later = calendar_from_cache([(raw,meta|{'evidence_id':meta['batch_id']})],
                                        required_range=(params['start_date'],params['end_date']))
            if later.empty or not all(later.year == year):
                raise ValueError('shadow_calendar_incomplete')
            publish(path, dict(receipt=record,dates=later.strftime('%Y-%m-%d').tolist()))
        evidence = reader.json(file_reference(settings,path))
        reader.file(dict(path=evidence['receipt']['manifest_path'],sha256=evidence['receipt']['manifest_sha256']))
        calendar = calendar.append(pd.DatetimeIndex(evidence['dates']))
    return calendar


def process_shadow(settings, *, prepare_entries=True):
    reader = PublicationReader(settings)
    base = finance_root(settings)
    path = base/'registration.json'
    if not path.exists():
        return []
    registration = file_reference(settings, path)
    plan = reader.json(registration)
    if 'execution_policy' not in plan:
        return []
    revision, policy, implementation = release(settings,reader,registration,plan)
    if policy != execution_policy():
        frozen=reader.json(implementation)['files_sha256']
        if any(frozen.get('src/quant_core/'+k+'.py')!=v for k,v in policy['source_hashes'].items()):
            raise ValueError('registered_execution_source_binding_invalid')
        run=frozen_function(reader,implementation,'forward_shadow','process_shadow')
        return run(settings,prepare_entries=prepare_entries)
    contract = BacktestContract.from_record(plan['execution'])
    if (contract.execution.stamp != STAMP_POLICY['sell_rate'] or contract.volume_policy != 'posttrade_only'
            or contract.incomplete_cycle_policy != 'continuous' or set(plan['methods']) != set(METHODS)
            or plan['phases'] != list(range(contract.rebalance_interval))):
        raise ValueError('unsupported_shadow_contract')
    _, deployment, calendar = registered(settings, reader, plan['momentum_deployment'])
    root = base/'accounts'
    emitted = []
    with exclusive_file_lock(root/'write.lock'), ExitStack() as stack:
        source = None
        def provider():
            nonlocal source
            if source is None:
                source = stack.enter_context(ReceiptSource(settings))
            return source
        sessions = {row['decision']:row['signal'] for row in plan['sessions']}
        first = calendar.get_loc(pd.Timestamp(min(sessions)))
        accounts = empty_accounts(METHODS, plan['phases'], contract)
        previous = None
        calendar = extend_calendar(settings, reader, calendar, root, provider, aware(actual_now()))
        for i, stamp in enumerate(calendar[first:]):
            day = str(stamp.date())
            prior = calendar[first+i-1]
            now = aware(actual_now())
            if close_available(prior) > now or (day > max(sessions) and not any(a['lots'] for a in accounts.values())):
                break
            folder = root/day
            end = folder/'close.json'
            scope = dict(registration=registration, execution_revision=revision,
                         prior_settlement=previous, day=day, session_index=i)
            if end.exists():
                previous = file_reference(settings, end)
                completed = reader.json(previous)
                if any(completed[k] != v for k,v in scope.items()):
                    raise ValueError('shadow_settlement_chain_invalid')
                accounts = completed['accounts']
                continue
            deadline = opening(day)
            def intent(kind, orders, **evidence):
                target = folder/(kind+'.json')
                publish(target, scope|dict(kind=kind,orders=orders,**evidence), deadline)
                emitted.append(file_reference(settings,target))
            if now < deadline:
                if not (folder/'exit.json').exists():
                    intent('exit', exit_orders(accounts,i))
                if prepare_entries and day in sessions and not (folder/'entry.json').exists():
                    signal = sessions[day]
                    if signal != str(prior.date()):
                        raise ValueError('nonadjacent_shadow_signal')
                    score_path = base/'predictions'/signal/'event.json'
                    if score_path.exists():
                        ref = file_reference(settings,score_path)
                        ranked = ranks(reader, reader.json(ref), day, signal, registration, contract.max_positions)
                        codes = sorted({code for picks in ranked.values() for _,_,code in picks})
                        market = MarketReceipts(provider(),reader,deployment)
                        prior_closes = market.prior_closes(prior,codes)
                        intent('entry',entry_orders(accounts,ranked,prior_closes,i,contract),
                               prediction=ref, receipts=market.references)
                break
            if now < close_available(stamp):
                break
            orders, intents = [], {}
            for kind in ('exit','entry'):
                target = folder/(kind+'.json')
                if target.exists():
                    ref = file_reference(settings,target)
                    item = reader.json(ref)
                    if (any(item[k]!=v for k,v in scope.items()) or item['kind']!=kind
                            or not close_available(prior)<=aware(item['recorded_at'])<deadline):
                        raise ValueError('invalid_shadow_intent_chain')
                    orders.extend(item['orders'])
                    intents[kind] = ref
            anchors = {}
            for account in accounts.values():
                for lot in account['lots'].values():
                    when = calendar[first+lot['mark_index']]
                    anchors.setdefault(lot['code'],set()).add((when,lot['mark']*lot['entry_post']/lot['basis']))
            codes = sorted(set(anchors)|{o['stock_code'] for o in orders if not o.get('preopen_rejection')})
            market = MarketReceipts(provider(),reader,deployment) if codes else None
            bars = market.market_bars(stamp,prior,codes,anchors) if market else {}
            accounts, fills = settle_accounts(accounts,orders,bars,i,contract)
            gaps = [k for k in ('exit','entry') if k not in intents and (k=='exit' or day in sessions)]
            publish(end, scope|dict(kind='paper_close',intents=intents,missing_preopen=gaps,
                    receipts=market.references if market else [], unquoted=sorted(set(codes)-set(bars)),
                    bars=bars, fills=fills, accounts=accounts))
            previous = file_reference(settings,end)
            emitted.append(previous)
    return emitted


def account_status(settings):
    base = finance_root(settings)
    reader = PublicationReader(settings)
    root = base/'accounts'
    path = base/'registration.json'
    if not path.exists():
        return dict(state='awaiting_registration', days=0, accounts=[], pairs=[], latest=None)
    registration = file_reference(settings,path)
    plan = reader.json(registration)
    if plan.get('execution_policy') is None:
        return dict(state='missing_execution_policy', days=0, accounts=[], pairs=[], latest=None)
    revision,policy,_ = release(settings,reader,registration,plan)
    differences = {tuple(pair):[] for pair in policy['primary_pairs']}
    latest, previous, summary = None, None, []
    gaps, market_gaps = [], []
    for path in sorted(root.glob('????-??-??/close.json')):
        latest = file_reference(settings,path)
        record = reader.json(latest)
        if (record['registration'] != registration or record.get('execution_revision') != revision
                or record['prior_settlement'] != previous):
            raise ValueError('shadow_status_chain_invalid')
        previous = latest
        accounts = record['accounts']
        if record['missing_preopen']:
            gaps.append(dict(day=record['day'], missing=record['missing_preopen']))
        if record['unquoted']:
            market_gaps.append(dict(day=record['day'], symbols=len(record['unquoted'])))
        for left,right in differences:
            differences[left,right].append(sum(accounts[f'{left}/{p}']['net_return']-
                         accounts[f'{right}/{p}']['net_return'] for p in plan['phases']) / len(plan['phases']))
        summary = [dict(account=name,cash=a['cash'],equity=a['equity'],positions=len(a['lots']),
                        stale_value=a['stale_value'],overdue_value=a['overdue_value'],costs=a['costs'])
                   for name,a in accounts.items()]
    pairs = [dict(left=a,right=b,days=len(values), mean_daily_bps=10000*sum(values)/len(values),
                  intervals={str(w): block_mean(pd.Series(values),w,policy['repeats'],policy['seed'])
                             if len(values)>=w else None for w in policy['block_lengths']})
             for (a,b),values in differences.items() if values]
    return dict(state='valued' if latest else 'awaiting_first_close', days=len(next(iter(differences.values()))),
                accounts=summary, pairs=pairs, latest=latest, missing_intents=gaps, market_gaps=market_gaps)
