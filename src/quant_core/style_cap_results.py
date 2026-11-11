"""覆盖、两端缺项、跨源核对和可复算的本地个股实例。"""
from collections import Counter
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_quality import read_raw
from .style_cap_financial import NAMESPACE
from .style_cap_panel import PINS
from .style_cap_sources import PROTOCOL
from .style_panel import save
from .style_review import StyleReview


def monthly_coverage(daily):
    fields=[]
    for f in ('size','bp'):
        sel=daily[['trade_date','pool','denominator',*[f+'_'+n for n in ('v1','v2','added','exited')]]].copy()
        sel.columns=['trade_date','pool','denominator','v1','v2','added','exited']
        sel['month']=sel.trade_date.dt.strftime('%Y-%m')
        sel['v1_days_ge100']=sel.v1.ge(100)
        sel['v2_days_ge100']=sel.v2.ge(100)
        sel['trade_days']=1
        g=sel.groupby(['month','pool'],as_index=False).sum(numeric_only=True)
        quantities=['denominator','v1','v2','added','exited','v1_days_ge100','v2_days_ge100','trade_days']
        g[quantities]=g[quantities].astype('int64')
        if not (g.v1+g.added-g.exited).eq(g.v2).all():
            raise ValueError('V1/V2 gain and exit accounting fails')
        for version in ('v1','v2'):
            g[version+'_rate']=g[version]/g.denominator.where(g.denominator>0)
        fields.append(g.assign(feature=f))
    result=pd.concat(fields,ignore_index=True).sort_values(['month','pool','feature'])
    return result[['month','pool','feature','denominator','v1','v1_rate','v2','v2_rate','added','exited',
                   'trade_days','v1_days_ge100','v2_days_ge100']]


def probe_review(view,pins,con,out):
    r=view.r
    old=next(e for ref in read(PROJECT_ROOT/'config/research_reference_v1.json')['audit_collections']
             for e in r.json(ref)['results'] if e['task']['id']=='factor_market_cap')
    old_frame,_=read_raw(r,old['record'])
    probe=r.json(pins['probe'])
    latest=next(e for e in probe['results'] if e['task']['id']=='repeat_80')
    recent,_=read_raw(r,latest['record'])
    pair=old_frame.merge(recent,on=['symbol','date'],suffixes=('_old','_new'),how='outer',validate='one_to_one',indicator=True)
    if not pair._merge.eq('both').all() or len(pair)!=80:
        raise ValueError('old 80-day control has missing or extra keys')
    con.register('paired',pair)
    repeat=con.execute("""SELECT count(*) AS pairs,count_if(market_cap_old IS DISTINCT FROM market_cap_new) AS changed,
        max(abs(market_cap_old-market_cap_new)) AS max_abs_change_cny,
        max(abs(market_cap_old/(q.plain_close*q.total_shares)-1)) AS max_v1_same_source_relative_error
        FROM paired p LEFT JOIN q ON q.stock_code=p.symbol AND q.trade_date=strptime(cast(p.date AS VARCHAR),'%Y%m%d')""").df().iloc[0]
    sample=view.results('market','packages')
    con.register('sample',sample)
    save(con,"""SELECT s.stock_code,s.day,s.stratum,s.reason,q.security_id,q.stage,q.price_volume_valid,
            q.plain_close,q.total_a_shares,q.total_shares,q.direct_cap,q.market_a,q.market_common,q.book_value,
            q.report_period,q.report_age_days,q.first_disclosure,q.anchor_public,q.anchor_source,q.book_source,
            q.direct_reason,q.book_reason,q.size,q.bp,q.retrieved_at,q.cap_batch
            FROM sample s LEFT JOIN q ON s.stock_code=q.stock_code AND s.day::DATE=q.trade_date
            ORDER BY s.stratum,s.day,s.stock_code""",out/'sample.parquet')
    windows=pd.DataFrame([*read(PROTOCOL)['events'],
        dict(id='review_restructuring_effective',code='300278.SZ',start='2021-12-29',end='2022-01-07'),
        dict(id='review_old_cap_reappears',code='300278.SZ',start='2022-04-08',end='2022-04-18'),
        dict(id='review_placement_dates',code='002140.SZ',start='2022-11-21',end='2022-12-07')])
    con.register('event_windows',windows)
    save(con,"""SELECT e.id,q.stock_code,q.trade_date,q.plain_close,q.direct_cap,q.total_a_shares,q.total_shares,
        q.direct_cap/nullif(q.plain_close,0) AS implied_total,q.market_a,q.market_common,q.book_value,q.size,q.bp,
        q.anchor_source,q.anchor_public,q.anchor_from,q.basis_day,q.direct_reason,q.book_reason
        FROM event_windows e JOIN q ON q.stock_code=e.code AND q.trade_date BETWEEN e.start::DATE AND e.end::DATE
        ORDER BY e.id,q.trade_date""",out/'event_windows.parquet')
    # 重叠请求保留各自获取记录，按实际键核查不同批次和密集月取数的一致性。
    frames=[]
    for item in probe['results']:
        if item['status']!='OK':
            raise ValueError('probe did not return data')
        f,_=read_raw(r,item['record'])
        frames.append(f.assign(request=item['task']['id'])[['request','symbol','date','market_cap']])
    con.register('probes',pd.concat(frames,ignore_index=True))
    overlap=con.execute("""SELECT count(*) AS requested_observations,count(distinct(symbol,date)) AS different_keys,
        count(q.security_id) AS in_frozen_pool,count_if(q.security_id IS NOT NULL AND
        q.direct_cap IS DISTINCT FROM p.market_cap) AS changed_between_batches FROM probes p LEFT JOIN q
        ON p.symbol=q.stock_code AND strptime(cast(p.date AS VARCHAR),'%Y%m%d')=q.trade_date""").df().iloc[0]
    if overlap.changed_between_batches:
        raise ValueError('conflicting overlapping direct market caps')
    return dict(original_retrieved_at=old['fetched_at'],repeat_retrieved_at=latest['fetched_at'],
                repeat=repeat.to_dict(),event_overlap={k:int(v) for k,v in overlap.items()})


def quarterly_review(view, pins, con, out):
    src=view.r.json(pins['sources'])
    con.read_parquet(str(view.r.file(src['outputs']['anchors']))).create_view('a')
    con.read_parquet(str(view.r.file(src['outputs']['statements']))).create_view('fiscal')
    con.execute("""CREATE TEMP TABLE quarter_checks AS SELECT a.symbol,a.period,a.close_date,a.disclosed,
        CASE WHEN q.total_shares IS NULL THEN 'unknown' WHEN q.total_shares=q.total_a_shares THEN 'A_equals_total'
        ELSE 'other_share_scope' END AS scope,q.direct_cap,a.cap_a_less_liabilities,a.cap_b_less_liabilities,
        a.F101001A,a.F101002A,a.F100401A,a.F100701A,a.F100801A,a.F100802A,a.assets,
        a.parent,a.capital,a.instruments,a.pb_implied_price,a.plain_close,q.fresh,
        abs(a.cap_a_less_liabilities/nullif(q.direct_cap,0)-1)<=0.00001 AS a_agrees,
        abs(a.cap_b_less_liabilities/nullif(q.direct_cap,0)-1)<=0.00001 AS b_agrees,
        abs(a.pb_implied_price/nullif(a.plain_close,0)-1)<=0.00001 AS price_agrees,
        a.a_clean AND q.fresh AND q.direct_cap>0 AND a.parent>0 AND q.total_a_shares=q.total_shares
            AND (a.instruments=0 OR f.ordinary_proof IS NOT NULL) AND NOT a.stated_preferred AND
            abs(a.capital-q.total_shares)<=0.5 AND price_agrees AS pb_comparable,
        abs((1/nullif(a.F100701A,0))/(a.parent/nullif(q.direct_cap,0))-1)<=0.00001 AS inverse_agrees
        FROM a JOIN q ON a.symbol=left(q.stock_code,6) AND a.close_date=q.trade_date
        JOIN fiscal f ON f.symbol=a.symbol AND f.period=a.period""")
    path=out/'fi_quarter_checks.parquet'
    save(con,"""SELECT symbol,period,close_date,disclosed,scope,plain_close,pb_implied_price,capital,parent,
        F100701A,direct_cap,cap_b_less_liabilities,b_agrees,1/nullif(F100701A,0) AS inverse_parent_pb,
        parent/nullif(direct_cap,0) AS same_period_parent_to_price FROM quarter_checks
        WHERE pb_comparable AND inverse_agrees IS DISTINCT FROM true ORDER BY symbol,period""",out/'pb_exceptions.parquet')
    save(con,"""SELECT scope,count(*) AS rows,count(distinct period) AS quarters,count_if(a_agrees) AS a_net_matches,
        count_if(b_agrees) AS b_net_matches,count_if(price_agrees) AS parent_pb_implied_price_matches,
        count_if(pb_comparable) AS comparable_pb,count_if(pb_comparable AND inverse_agrees) AS inverse_pb_matches,
        count_if(abs(F101001A-assets/nullif(F100801A,0))<=0.00000051) AS asset_ratio_A_matches,
        count_if(abs(F101002A-assets/nullif(F100802A,0))<=0.00000051) AS asset_ratio_B_matches
        FROM quarter_checks GROUP BY scope ORDER BY scope""",path)
    return path


def example_report(con,out):
    sample=con.read_parquet(str(out/'sample.parquet')).df()
    # 普通样本和定向事件分列，避免以事件差异挑选收益案例。
    ordinary=sample.loc[sample.stratum.eq('seeded_board_year') & sample.bp.notna()].head(4)
    target=sample.loc[sample.stock_code.isin(['300750.SZ','000725.SZ','600030.SH','600519.SH','600900.SH','000001.SZ']) &
                      sample.stratum.eq('targeted')]
    frame=pd.concat([ordinary,target],ignore_index=True)
    lines=['# 直接日市值和普通股净资产 · 本地样例','',
           '市值与净资产用元。Size = ln(A股市值 / 1元)，BP = 普通股净资产 / 同范围市值。破折号表示缺项。','',
           '|证券|报价日|供方直接市值|核准A股市值|BP市值分母|归母普通股净资产|报告期 / 披露日|Size|BP|市值 / 净资产证据|',
           '|---|---|---:|---:|---:|---:|---|---:|---:|---|']
    def fmt(v,d):
        return '—' if pd.isna(v) else f'{v:,.{d}f}'
    for row in frame.itertuples(index=False):
        period='—' if pd.isna(row.report_period) else str(pd.Timestamp(row.report_period).date())
        first='—' if pd.isna(row.first_disclosure) else str(pd.Timestamp(row.first_disclosure).date())
        lines.append('|'+ '|'.join([row.stock_code,str(row.day),fmt(row.direct_cap,2),fmt(row.market_a,2),
                  fmt(row.market_common,2),fmt(row.book_value,2),period+' / '+first,fmt(row.size,6),
                  fmt(row.bp,6),row.direct_reason+' / '+(row.book_source if pd.notna(row.book_source) else row.book_reason)])+'|')
    path=out/'examples.md'
    path.write_text('\n'.join(lines)+'\n',encoding='utf8',newline='\n')
    return path


def review(settings):
    pins=read(PINS)
    view=StyleReview(settings)
    r=view.r
    panel=r.json(pins['panel'])
    parts=[r.json(x)['outputs'] for x in panel['months'].values()]
    deps=dict(panel=pins['panel'],sources=pins['sources'],probe=pins['probe'],collections=pins['collections'],
              market=view.pins['market'],protocol=sha256(PROTOCOL),implementation=sha256(Path(__file__)))
    root=settings.reports/NAMESPACE/'quality'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':4,'memory_limit':'2GB'}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            con.read_parquet([str(r.file(x['characteristics'])) for x in parts]).create_view('q')
            daily=con.read_parquet([str(r.file(x['daily_coverage'])) for x in parts]).df()
            monthly=monthly_coverage(daily)
            if len(monthly)!=280 or not daily[['both','only_market_missing','only_book_missing','both_missing']].sum(axis=1).eq(daily.denominator).all():
                raise ValueError('missingness quadrants do not sum to denominator')
            monthly.to_csv(out/'monthly.csv',index=False,encoding='utf-8-sig',float_format='%.10f',lineterminator='\n')
            con.register('days',daily)
            save(con,"""SELECT pool,stage,count(*) AS trade_days,count_if(denominator>=100) AS eligible_days,
                count_if(size_v2>=100) AS size_days,count_if(bp_v2>=100) AS bp_days,
                count_if("both">=100) AS common_days,sum(denominator) AS rows,sum("both") AS "both",
                sum(only_market_missing) AS only_market_missing,sum(only_book_missing) AS only_book_missing,
                sum(both_missing) AS both_missing FROM days GROUP BY ALL ORDER BY pool,stage""",out/'stages.parquet')
            con.execute("""CREATE TEMP VIEW pools AS SELECT *,d.pool FROM q CROSS JOIN (VALUES('all'),('price_volume')) d(pool)
                WHERE d.pool='all' OR price_volume_valid""")
            save(con,"""SELECT pool,market_reason,book_reason,book_source,count(*) AS rows FROM pools
                GROUP BY ALL ORDER BY pool,rows DESC""",out/'reasons.parquet')
            # 按尚可恢复的量价证券日排取证顺序，只汇总缺市值且净资产已齐的连续区间。
            save(con,"""WITH observations AS (SELECT security_id,stock_code,trade_date,anchor_from,price_volume_valid,
                direct_reason='share_regime_changed_or_cap_conflict' AND book_value>0 AS missing,
                direct_cap/nullif(plain_close,0) AS implied_shares FROM q),
                boundaries AS (SELECT *,coalesce(missing IS DISTINCT FROM lag(missing) OVER w OR
                anchor_from IS DISTINCT FROM lag(anchor_from) OVER w,true) AS changed FROM observations
                WINDOW w AS (PARTITION BY security_id,stock_code ORDER BY trade_date)),
                ordered AS (SELECT *,sum(changed::INT) OVER(PARTITION BY security_id,stock_code ORDER BY trade_date) AS run
                FROM boundaries) SELECT security_id,stock_code,min(trade_date) AS first_day,max(trade_date) AS last_day,
                count(*) AS rows,count_if(price_volume_valid) AS eligible,min(implied_shares) AS minimum_implied,
                max(implied_shares) AS maximum_implied FROM ordered WHERE missing GROUP BY security_id,stock_code,run
                ORDER BY eligible DESC,stock_code,first_day""",out/'market_gap_windows.parquet')
            save(con,"""SELECT pool,count(*) AS rows,count_if(direct_cap>0) AS positive_direct,
                count_if(market_common IS NOT NULL) AS market_ok,count_if(book_value IS NOT NULL) AS book_ok,
                count_if(direct_reason IN ('special_or_unclear_share_scope','share_scope_unknown')) share_scope,
                count_if(book_reason='nonordinary_equity_unresolved') AS unknown_nonordinary,
                count_if(parent_equity<0) AS negative_parent,count_if(signed_common<0) AS negative_ordinary,
                count_if(signed_common=0) AS zero_ordinary,
                count_if(book_reason='disclosure_date_missing_or_conflict') AS missing_disclosure,
                count_if(book_reason='report_outside_250_days') AS stale_report,
                count_if(direct_reason='share_regime_changed_or_cap_conflict') AS market_regime,
                count_if(direct_reason='same_day_cap_share_disagreement') AS incompatible_same_day,
                count_if(direct_reason='qualified_direct_close' AND abs(direct_cap/(plain_close*total_a_shares)-1)>0.00001) AS admitted_conflict,
                count_if(book_source='two_current_statements') AS two_statements,
                count_if(book_source='current_signed_components') AS signed_components,
                count_if(book_source='current_reconciled_prior_dual') AS prior_corroboration,
                count_if(book_source='reported_nonordinary_amount') AS explicit_instruments,
                count_if(bp IS NOT NULL AND (abs(bp-book_value/market_common)>1e-12 OR
                    report_age_days>250 OR first_disclosure>=trade_date::DATE)) AS invalid_bp,
                count_if(size IS NOT NULL AND abs(size-ln(market_a))>1e-12) AS invalid_size
                FROM pools GROUP BY pool ORDER BY pool""",out/'flags.parquet')
            qa=con.read_parquet(str(out/'flags.parquet')).df()
            if qa.invalid_bp.any() or qa.invalid_size.any() or qa.admitted_conflict.any():
                raise ValueError('numeric or historical clock discrepancy')
            src=r.json(pins['sources'])
            controls=r.json(src['outputs']['dictionary'])['cases']
            end_controls=con.execute("""SELECT count_if(instruments<>0 AND a_clean) AS nonzero_controls,
                count_if(instruments<>0 AND a_clean AND a_reconciled) AS false_zero,
                count_if(instruments<0 AND a_clean) AS negative_controls FROM read_parquet(?)
                WHERE strftime(period,'%m-%d') IN ('03-31','06-30','09-30','12-31')""",
                [str(r.file(src['outputs']['statements']))]).df().iloc[0]
            clock_errors=con.execute("""SELECT count(*) FROM q WHERE
                (stated_preferred AND (first_disclosure IS NULL OR first_disclosure>=trade_date::DATE OR
                 publication_status='actual_publication_conflict')) OR (book_value>0 AND (
                 parent_day>=trade_date::DATE OR instrument_day>=trade_date::DATE OR
                 (book_source='current_reconciled_prior_dual' AND previous_dual_day>first_disclosure) OR
                 (book_source='period_filing_reconciled' AND filing_day>=trade_date::DATE)))""").fetchall()[0][0]
            if end_controls.false_zero or clock_errors: raise ValueError('quarterly negative control or publication clock failed')
            repeat=probe_review(view,pins,con,out)
            qref=quarterly_review(view,pins,con,out)
            examples=example_report(con,out)
            exposure={}
            con.read_parquet([str(r.file(x['parameters'])) for x in parts]).create_view('params')
            con.read_parquet([str(r.file(x['style_exposures'])) for x in parts]).create_view('exposures')
            for f in ('size','bp'):
                result=con.execute(f"""WITH t AS (SELECT trade_date,count({f}) n,avg({f}) mu,stddev_pop({f}) sd
                    FROM exposures GROUP BY 1) SELECT count_if(n>0),count_if(CASE WHEN n_{f}>=100 AND sd_{f}>0
                    THEN n<>n_{f} OR abs(mu)>1e-8 OR abs(sd-1)>1e-8 ELSE n<>0 END) FROM t JOIN params USING(trade_date)""").fetchall()[0]
                if result[1]: raise ValueError('daily exposure scope, mean or variance differs')
                exposure[f]=result[0]
            all_refs=[pins['probe'],*pins['collections']]
            attempts=Counter()
            failed=Counter()
            response_bytes=0
            for ref in all_refs:
                rep=r.json(ref)
                attempts.update(t['kind'] for t in rep['network_transfers'])
                failed.update(e['category'] for e in rep['attempts'] if e['status']=='ERROR')
                response_bytes+=sum(t['response_body_bytes'] for t in rep['network_transfers'])
            json_new(out/'review.json',dict(**repeat,explicit_controls=controls,
                quarter_end_controls={k:int(v) for k,v in end_controls.items()},clock_errors=clock_errors,daily_exposures=exposure,
                requests=dict(attempts),failures=dict(failed),response_body_bytes=response_bytes,
                model_training=0,prospective_receipts=False))
        return dict(monthly=out/'monthly.csv',stages=out/'stages.parquet',reasons=out/'reasons.parquet',
                    flags=out/'flags.parquet',sample=out/'sample.parquet',events=out/'event_windows.parquet',
                    gap_windows=out/'market_gap_windows.parquet',
                    quarterly=qref,pb_exceptions=out/'pb_exceptions.parquet',examples=examples,
                    review=out/'review.json'),dict(months=70,monthly_rows=280)
    with exclusive_file_lock(settings.state/'style-cap-results-v2.lock'):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
