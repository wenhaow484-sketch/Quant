"""固定测试集尾部诊断与两个候选价量因子的字段验收。"""
import pandas as pd

from .config import within_root
from .infra.hashing import sha256
from .infra.artifacts import read_json_reference


def factor_sources(settings, history, *, periods=None):
    sources = {k: [] for k in ('daily_prices', 'adjusted_close', 'status_daily')}
    for period, item in sorted(history['monthly'].items()):
        if periods is not None and period not in periods:
            continue
        base = item['base_core']
        manifest = read_json_reference(settings, base['manifest'])
        for part in manifest['files']:
            if part['table'] in sources:
                path = within_root(within_root(settings.warehouse, base['root']), part['path'])
                if sha256(path) != part['sha256']:
                    raise ValueError('因子输入Core哈希不符')
                sources[part['table']].append(str(path))
    return sources


def prepare_factors(con, sources, calendar, *, identities=None):
    # 新旧入口共用唯一公式；旧诊断列名只作兼容别名。
    from .price_volume_features import prepare_factor_table
    prepare_factor_table(con, sources, calendar, identities=identities)
    con.execute("ALTER TABLE factors ADD COLUMN amount_ratio DOUBLE")
    con.execute("ALTER TABLE factors ADD COLUMN realized_vol DOUBLE")
    con.execute("UPDATE factors SET amount_ratio=amount_ratio_5_20,realized_vol=realized_vol_20")


def diagnostics(con, rank_paths, delist):
    con.register('delist_facts', pd.DataFrame(list(delist.items()), columns=['stock_code','delisted_date']))
    con.execute('''CREATE TEMP TABLE scored AS WITH ranks AS (
        SELECT r.*, count(*) OVER (PARTITION BY trade_date) AS day_pool
        FROM read_parquet(?) r WHERE stage='test'
    )
    SELECT r.*,f.amount,f.amount_ratio,f.realized_vol,
        d.delisted_date IS NOT NULL AND r.label_open_post_exit_date_20>=d.delisted_date AS delisted_by_exit,
        CASE WHEN right(r.stock_code,2)='SH' AND starts_with(r.stock_code,'68') THEN 'STAR'
             WHEN starts_with(r.stock_code,'30') THEN 'ChiNext'
             WHEN right(r.stock_code,2)='SH' THEN 'SH_main' ELSE 'SZ_main' END AS board
    FROM ranks r LEFT JOIN factors f USING(stock_code,trade_date)
    LEFT JOIN delist_facts d USING(stock_code)''', [rank_paths])
    con.execute('''CREATE TEMP TABLE tier AS SELECT * FROM scored
        CROSS JOIN (VALUES ('Top4',4),('Top10',10),('Top20',20),('Top50',50),('Q1',NULL)) AS tiers(tier, n)
        WHERE xgb_rank<=coalesce(n,ceil(day_pool/5.0))''')
    stats = con.sql('''SELECT tier, count(*) AS selected, count(DISTINCT stock_code) AS codes,
        count_if(observed) AS observed, count_if(NOT observed AND label_open_post_status_20
            NOT IN ('calendar_right_boundary','missing_selected_month_context')) AS missing_before_edge,
        count_if(label_open_post_status_20 IN ('calendar_right_boundary','missing_selected_month_context')) AS right_edge,
        count_if(label_open_post_status_20='entry_suspended') AS entry_suspended,
        count_if(label_open_post_status_20='planned_exit_suspended') AS exit_suspended,
        count_if(delisted_by_exit) AS known_delisted_by_exit,
        avg(label_open_post_20) FILTER (WHERE observed) AS mean_quote,
        min(label_open_post_20) FILTER (WHERE observed) AS worst_quote,
        quantile_cont(label_open_post_20,[.01,.05,.5,.95]) FILTER (WHERE observed) AS return_quantiles,
        quantile_cont(xgb,[.05,.5,.95]) AS score_quantiles,
        count(realized_vol) AS vol_valid, median(realized_vol) AS median_vol,
        count(amount_ratio) AS amount_ratio_valid, median(amount_ratio) AS median_amount_ratio,
        median(amount) AS median_amount_cny
    FROM tier GROUP BY tier ORDER BY tier''').df()
    days = con.sql('''SELECT tier,trade_date,count(*) selected,count_if(observed) observed,
        avg(label_open_post_20) FILTER (WHERE observed) AS quote
        FROM tier GROUP BY ALL ORDER BY tier,trade_date''').df()
    tail = con.sql('''WITH thresholds AS (
        SELECT tier,quantile_cont(label_open_post_20,.05) FILTER (WHERE observed) AS q05 FROM tier GROUP BY tier)
        SELECT tier,avg(label_open_post_20) AS mean_below_q05 FROM tier JOIN thresholds USING(tier)
        WHERE observed AND label_open_post_20<=q05 GROUP BY tier''').df()
    concentration = con.sql('''WITH codes AS (SELECT tier,stock_code,count(*) n FROM tier GROUP BY ALL)
        SELECT tier,max(n) AS max_code_count,sum(n) AS denominator,
            list(stock_code ORDER BY n DESC,stock_code)[1:10] AS most_selected
        FROM codes GROUP BY tier ORDER BY tier''').df()
    boards = con.sql('SELECT tier,board,count(*) n FROM tier GROUP BY ALL ORDER BY tier,board').df()
    misses = con.sql('''SELECT tier,label_open_post_status_20,count(*) n FROM tier
                         WHERE NOT observed GROUP BY ALL ORDER BY tier,label_open_post_status_20''').df()
    factor_stats = con.sql('''SELECT count(*) AS candidates, count(amount_ratio) AS amount_valid,
        count(realized_vol) AS vol_valid,count_if(amount IS NULL) AS invalid_amount_today,
        count_if(NOT isfinite(amount_ratio)) AS amount_nonfinite,count_if(NOT isfinite(realized_vol)) AS vol_nonfinite,
        count_if(abs(amount_ratio)>2) AS extreme_amount,count_if(realized_vol>2) AS extreme_vol,
        quantile_cont(amount_ratio,[0,.01,.5,.99,1]) AS amount_quantiles,
        quantile_cont(realized_vol,[0,.01,.5,.99,1]) AS vol_quantiles
        FROM scored''').df()
    monthly = con.sql('''SELECT strftime(trade_date,'%Y-%m') AS month,count(*) n,
        count(amount_ratio) amount_valid,count(realized_vol) vol_valid
        FROM scored GROUP BY month ORDER BY month''').df()
    correlations = con.sql('''SELECT trade_date,
        corr(amount_ratio,mom_5) AS amount_mom5,corr(amount_ratio,mom_10) AS amount_mom10,
        corr(amount_ratio,mom_20) AS amount_mom20,corr(realized_vol,mom_5) AS vol_mom5,
        corr(realized_vol,mom_10) AS vol_mom10,corr(realized_vol,mom_20) AS vol_mom20
        FROM scored GROUP BY trade_date ORDER BY trade_date''').df()
    extremes = con.sql('''SELECT stock_code,trade_date,amount,amount_ratio,realized_vol
        FROM scored ORDER BY realized_vol DESC NULLS LAST, stock_code,trade_date LIMIT 20''').df()
    return dict(tiers=stats.merge(tail,on='tier').merge(days.groupby('tier').quote.mean().rename('daily_mean_quote'),on='tier'),
                tier_days=days, concentration=concentration, boards=boards, missing=misses,
                factors=factor_stats, factor_months=monthly, factor_correlations=correlations, factor_extremes=extremes)
