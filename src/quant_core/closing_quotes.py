"""沪深盘后基础行情。仅接收来源批次，不生成预测或修改历史月度发布。"""
from contextlib import ExitStack
from dataclasses import replace
import json

import duckdb
import pandas as pd

from .bulk_capacity import PLAIN_FIELDS
from .bulk_quality import validate_response
from .config import PROJECT_ROOT
from .forward_campaign import close_available
from .forward_inputs import get_pool, observations, price_requests, state_requests
from .interface_probe import PandaDataProbeProvider
from .lake import Lake, request_key
from .prediction_archive import actual_now, aware
from .published_experiments import PublicationReader
from .reference_quality import check_keys
from .research_dataset import KEY, is_shsz_ashare


PLAIN = 'get_stock_daily'
POST = 'get_stock_daily_post'
PRICE_FIELDS = {PLAIN: PLAIN_FIELDS, POST: ['open', 'close']}


class _CloseProvider(PandaDataProbeProvider):
    def __init__(self, settings):
        super().__init__(settings)
        self.max_calls = None
        self.timeout = 45
        self._approved = set()

    def _params(self, method, params):
        # The SDK may append to a supplied field list. Preserve the signed request.
        return super()._params(method, {k: v.copy() if isinstance(v, list) else v for k, v in params.items()})


def _unit_source(reader):
    pins = json.loads((PROJECT_ROOT / 'config/research_reference_v1.json').read_bytes())
    accepted = reader.json(pins['inputs']['acceptance'])
    plan_ref = accepted['monthly'][max(accepted['monthly'])]['price_plan']
    contract = reader.json(plan_ref)['unit_contract']
    if (not accepted['pass'] or contract['verified'] is not True or not contract['evidence']
            or contract['volume_shares_scale'] != 1 or contract['amount_cny_scale'] != 1):
        raise ValueError('closing_quote_unit_evidence_missing')
    return plan_ref


def _quality(method, params, wanted, frame):
    quality = validate_response(method, params, wanted, frame)
    if quality['pass'] and method == 'get_trade_list':
        shares = frame.loc[frame.symbol.map(is_shsz_ashare)]
        exchanges = shares.assign(exchange=shares.symbol.str[-2:]).groupby('date').exchange.nunique()
        if len(exchanges) != len(wanted['dates']) or exchanges.ne(2).any():
            quality['pass'] = False
            quality['findings'].append({'check': 'missing_exchange', 'severity': 'ERROR'})
    return quality


def _fetch_batches(requests, lake, prior, stack, holder, expected):
    results = []
    for (method, params), wanted in zip(requests, expected, strict=True):
        key = request_key(method, params)
        record = lake.cached(method, params)
        if record is None and prior is not None:
            row = prior.execute('SELECT * FROM raw_batches WHERE request_key=? ORDER BY fetched_at DESC, batch_id DESC LIMIT 1', [key]).fetchone()
            record = lake._record(row) if row else None
        # A request made intraday can have the right key but only part of the session.
        last = params.get('end_date') or max(params['date'])
        if record and aware(record['fetched_at']) >= close_available(last):
            frame, meta = lake.read_raw(record)
            if meta['request_key'] != key or meta['params'] != params or meta['method'] != method:
                raise ValueError('closing_quote_cache_scope_mismatch')
            if _quality(method, params, wanted, frame)['pass']:
                results.append(record)
                continue
        if not holder:
            provider = stack.enter_context(_CloseProvider(lake.settings))
            provider.meta['scope'] = 'shsz_closing_quote_receipts_v1'
            holder.append(provider)
        provider = holder[0]
        provider._approved.add(key)
        frame = provider.fetch(method, params)
        record = lake.save_raw(method, params, frame, provider.meta, provider.sensitive_values)
        quality = _quality(method, params, wanted, frame)
        if not quality['pass']:
            reason = ','.join(f['check'] for f in quality['findings'] if f['severity'] == 'ERROR')
            raise ValueError(f'closing_quote_source_incomplete:{method}:{last}:{reason}')
        results.append(record)
    return results


def _requests_for_prices(days, pool, method):
    symbols = sorted(pool.stock_code.unique())
    # Shared verified 20,000 security-day envelope and the independent split sample.
    requests = price_requests(days, symbols)
    if method == PLAIN:
        requests = [(PLAIN, p | {'fields': []}) for _, p in requests]
    key_frame = pool[KEY].assign(trade_date=pool.trade_date.dt.strftime('%Y%m%d'))
    expected = [{'keys': key_frame.loc[key_frame.stock_code.isin(p['symbol'])].values.tolist()} for _, p in requests]
    return requests, expected


def _combine_price_batches(reader, records, requests, fields):
    raw = [frame for _, frame in observations(reader, records, requests, PRICE_FIELDS)]
    main_count = len(requests)
    witness_codes = requests[-1][1]['symbol']
    if len(requests) > 1 and set(witness_codes).issubset(
            code for _, params in requests[:-1] for code in params['symbol']):
        main_count -= 1
    result = pd.concat(raw[:main_count], ignore_index=True)
    check_keys(result, KEY)
    if main_count < len(raw):
        columns = KEY + fields
        first = result.loc[result.stock_code.isin(witness_codes), columns]
        repeat = raw[-1][columns]
        pd.testing.assert_frame_equal(first.sort_values(KEY).reset_index(drop=True),
                                      repeat.sort_values(KEY).reset_index(drop=True),
                                      check_dtype=False, check_exact=True)
    return result


def _join_prices(pool, plain, post):
    plain = plain.rename(columns={'trade_status': 'trade_status_native', 'volume': 'volume_native',
                                  'amount': 'amount_native', 'evidence_id': 'plain_batch', 'observed_at': 'plain_received_at'})
    post = post.rename(columns={'open': 'open_post', 'close': 'close_post', 'evidence_id': 'post_batch',
                                'observed_at': 'post_received_at'})
    result = pool.merge(plain, on=KEY, how='left', validate='one_to_one').merge(post, on=KEY, how='left', validate='one_to_one')
    if result[['plain_batch', 'post_batch']].isna().any().any():
        raise ValueError('closing_quote_missing_pool_keys')
    for field in ['open','high','low','close','pre_close','open_post','close_post','volume_native','amount_native','limit_up','limit_down']:
        result[field] = pd.to_numeric(result[field], errors='raise')
    status = result.trade_status_native.astype(str)
    if (~status.isin(['0', '1']) | status.eq('1').ne(result.is_suspended)).any():
        raise ValueError('closing_quote_status_conflict')
    result['trade_status_native'] = status
    volume = result.volume_native
    amount = result.amount_native
    vwap = amount.div(volume.where(volume.gt(0)))
    valid = ((volume.gt(0) & vwap.between(result.low - .011, result.high + .011))
             | (volume.eq(0) & amount.eq(0)))
    result['volume_shares'] = volume.where(valid)
    result['amount_cny'] = amount.where(valid)
    result['quantity_anomaly'] = ~valid
    result['units_verified'] = valid
    return result


def collect_quotes_range(settings, days):
    """Return ISO day -> (the day's complete T∪S panel, signed receipt references).

    Supply consecutive exchange sessions from one calendar month. The caller binds
    the trading calendar. A retried call reuses verified completed Raw batches.
    """
    days = pd.DatetimeIndex(pd.to_datetime(list(days), errors='raise'))
    if (not len(days) or days.tz is not None or days.hasnans or days.has_duplicates
            or not days.is_monotonic_increasing or not days.normalize().equals(days)
            or days[0].to_period('M') != days[-1].to_period('M') or close_available(days[-1]) > aware(actual_now())):
        raise ValueError('closing_quote_date_range_invalid')
    reader = PublicationReader(settings)
    units = _unit_source(reader)
    previous = settings.state / 'forward_receipts_v1.duckdb'
    local = replace(settings, catalog=settings.state/'closing_quotes_v1.duckdb')
    with ExitStack() as stack:
        lake = stack.enter_context(Lake(local))
        stack.enter_context(lake.writer())
        prior = stack.enter_context(duckdb.connect(str(previous), read_only=True)) if previous.is_file() else None
        provider = []
        # Market-wide boolean tables contain even the false rows. Keep each
        # response below three sessions while price batches can cover the month.
        pool_parts, records = [], []
        for offset in range(0, len(days), 3):
            sessions = days[offset:offset + 3]
            requests = state_requests(sessions)
            expected = [{'dates': sessions.strftime('%Y%m%d').tolist()} for _ in requests]
            state_records = _fetch_batches(requests, lake, prior, stack, provider, expected)
            pool_parts.append(get_pool(reader, sessions, state_records))
            records.extend(state_records)
        pool = pd.concat(pool_parts, ignore_index=True)
        batches, repeat_counts = {}, {}
        for method, fields in PRICE_FIELDS.items():
            requests, expected = _requests_for_prices(days, pool, method)
            received = _fetch_batches(requests, lake, prior, stack, provider, expected)
            batches[method] = _combine_price_batches(reader, received, requests, fields)
            repeat_counts[method] = len(requests[-1][1]['symbol']) if len(requests) > 1 else 0
            records.extend(received)
    result = _join_prices(pool, batches[PLAIN], batches[POST])
    output = {}
    for day, frame in result.groupby('trade_date', sort=True):
        iso = day.date().isoformat()
        details = dict(trade_date=iso, scope='shsz_trade_or_suspended', rows=len(frame),
                       unit_source=units, raw_receipts=records, latest_received_at=max(r['fetched_at'] for r in records),
                       independent_repeat_symbols=repeat_counts, quantity_anomalies=int(frame.quantity_anomaly.sum()),
                       post_adjustment='vendor_batch_scale')
        output[iso] = frame.sort_values('stock_code').reset_index(drop=True), details
    return output


def collect_quotes(settings, day):
    iso = pd.Timestamp(day).date().isoformat()
    return collect_quotes_range(settings, [iso])[iso]
