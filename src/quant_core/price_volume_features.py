"""两项量价特征的唯一计算实现；完整市场时钟，固定窗口，不填补。"""
import pandas as pd


def feature_context(calendar, period, available_periods):
    days = pd.DatetimeIndex(calendar)
    target = days[days.strftime('%Y-%m') == period]
    if not len(target) or not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError('目标月份或市场日历无效')
    first = days.get_loc(target[0])
    left = max(0, first-24)
    required = sorted(set(days[left:days.get_loc(target[-1])+1].strftime('%Y-%m')))
    available = [p for p in required if p in available_periods]
    return dict(period=period, first_day=days[left], last_day=target[-1], periods=available,
        missing_periods=sorted(set(required)-set(available)), missing_calendar_prefix=max(0,24-first))


def prepare_factor_table(con, sources, calendar, *, identities=None, start=None, end=None):
    """Mart只提供已验证身份/当日代码；所有量价来自同一冻结Core。"""
    days = pd.DatetimeIndex(calendar)
    if not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError('因子市场日历重复或乱序')
    con.register('market_clock', pd.DataFrame({'trade_date': days, 'seq': range(len(days))}))
    filters, args = [], []
    if identities is not None:
        filters.append('m.security_id IN (SELECT unnest(?))')
        args.append(sorted(identities))
    if start is not None:
        filters.append('m.trade_date>=?')
        args.append(start)
    if end is not None:
        filters.append('m.trade_date<=?')
        args.append(end)
    where = 'WHERE '+' AND '.join(filters) if filters else ''
    # 以Mart身份键为锚，不用INNER JOIN悄悄丢失缺行情的证券日。
    con.execute(f'''CREATE OR REPLACE TEMP TABLE factor_inputs AS
        SELECT m.stock_code,m.trade_date,m.security_id,c.seq,
            s.is_suspended IS TRUE AS suspended,
            s.is_suspended IS NULL OR cast(p.trade_status_native AS varchar) IS DISTINCT FROM '0' AS state_unknown,
            p.units_verified IS DISTINCT FROM TRUE AS units_unknown,
            p.amount_cny IS NULL OR NOT isfinite(p.amount_cny) OR p.amount_cny<=0 AS invalid_amount,
            a.close_post IS NULL OR NOT isfinite(a.close_post) OR a.close_post<=0 AS invalid_close,
            CASE WHEN s.is_suspended IS FALSE AND cast(p.trade_status_native AS varchar)='0'
                AND p.units_verified IS TRUE AND isfinite(p.amount_cny) AND p.amount_cny>0 THEN p.amount_cny END AS amount,
            CASE WHEN s.is_suspended IS FALSE AND cast(p.trade_status_native AS varchar)='0'
                AND isfinite(a.close_post) AND a.close_post>0 THEN a.close_post END AS post_close
        FROM read_parquet(?,union_by_name=true) m JOIN market_clock c USING(trade_date)
        LEFT JOIN read_parquet(?,union_by_name=true) p USING(stock_code,trade_date)
        LEFT JOIN read_parquet(?,union_by_name=true) a USING(stock_code,trade_date)
        LEFT JOIN read_parquet(?,union_by_name=true) s USING(stock_code,trade_date) {where}''',
        [sources[k] for k in ('mart','daily_prices','adjusted_close','status_daily')]+args)
    if con.execute('''SELECT count(*)<>count(DISTINCT (security_id,trade_date))
            OR count_if(security_id IS NULL)>0 FROM factor_inputs''').fetchone()[0]:
        raise ValueError('因子稳定身份键缺失、重复或连接膨胀')
    con.execute('''CREATE OR REPLACE TEMP TABLE factors AS WITH returns AS (
        SELECT *, CASE WHEN seq-lag(seq) OVER d=1 THEN post_close/lag(post_close) OVER d-1 END AS r
        FROM factor_inputs WINDOW d AS (PARTITION BY security_id ORDER BY trade_date)
    ), windows AS (
        SELECT *,count(*) OVER w25 AS rows25,count(*) OVER w21 AS rows21,
            seq-lag(seq,24) OVER d AS span25,seq-lag(seq,20) OVER d AS span21,
            count(amount) OVER recent AS recent_count,count(amount) OVER earlier AS earlier_count,
            avg(amount) OVER recent AS recent_amount,avg(amount) OVER earlier AS earlier_amount,
            count(r) FILTER(WHERE isfinite(r)) OVER w20 AS return_count,
            stddev_samp(CASE WHEN isfinite(r) THEN r END) OVER w20 AS vol,
            count_if(suspended) OVER w25 AS amount_suspended,count_if(state_unknown) OVER w25 AS amount_unknown,
            count_if(units_unknown) OVER w25 AS amount_units_unknown,
            count_if(suspended) OVER w21 AS vol_suspended,count_if(state_unknown) OVER w21 AS vol_unknown
        FROM returns WINDOW d AS (PARTITION BY security_id ORDER BY trade_date),
            w25 AS (d ROWS BETWEEN 24 PRECEDING AND CURRENT ROW),
            w21 AS (d ROWS BETWEEN 20 PRECEDING AND CURRENT ROW),
            w20 AS (d ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
            recent AS (d ROWS BETWEEN 4 PRECEDING AND CURRENT ROW),
            earlier AS (d ROWS BETWEEN 24 PRECEDING AND 5 PRECEDING)
    ), reasons AS (
        SELECT *,
            CASE WHEN rows25<25 THEN 'insufficient_history'
                 WHEN span25<>24 THEN 'nonconsecutive_market_days'
                 WHEN amount_suspended>0 THEN 'suspended_window'
                 WHEN amount_unknown>0 THEN 'unknown_or_nontrading_state'
                 WHEN amount_units_unknown>0 THEN 'unverified_amount_units'
                 WHEN recent_count<>5 OR earlier_count<>20 THEN 'invalid_amount_window'
                 WHEN NOT isfinite(ln(recent_amount/earlier_amount)) THEN 'nonfinite_calculation'
                 ELSE 'valid' END AS amount_ratio_5_20_status,
            CASE WHEN rows21<21 THEN 'insufficient_history'
                 WHEN span21<>20 THEN 'nonconsecutive_market_days'
                 WHEN vol_suspended>0 THEN 'suspended_window'
                 WHEN vol_unknown>0 THEN 'unknown_or_nontrading_state'
                 WHEN return_count<>20 THEN 'invalid_price_or_return_window'
                 WHEN NOT isfinite(vol*sqrt(252)) THEN 'nonfinite_calculation'
                 ELSE 'valid' END AS realized_vol_20_status
        FROM windows
    ) SELECT security_id,stock_code,trade_date,amount,post_close,
        CASE WHEN amount_ratio_5_20_status='valid' THEN ln(recent_amount/earlier_amount) END AS amount_ratio_5_20,
        CASE WHEN realized_vol_20_status='valid' THEN vol*sqrt(252) END AS realized_vol_20,
        amount_ratio_5_20_status,realized_vol_20_status
    FROM reasons''')
