"""直接日市值与普通股净资产独立验收。V2 仅左连原 70 个月候选。"""
from collections import defaultdict
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .style_cap_financial import NAMESPACE
from .style_cap_sources import PROTOCOL, market_tasks
from .style_panel import KEY, ORDER, save, standardize
from .style_market import EVIDENCE as V1_EVIDENCE
from .style_review import StyleReview

PINS=PROJECT_ROOT/'config/style_cap_release_v2.json'
EVENTS=PROJECT_ROOT/'config/style_cap_events_v2.json'


def raw_records(view, pins):
    expected={t['id']:t for t in market_tasks(view,'monthly')}
    records={}
    for receipt in pins['collections']:
        for entry in view.r.json(receipt)['results']:
            task=entry['task']
            if task!=expected.get(task['id']):
                raise ValueError('market request outside the frozen plan')
            if entry['status'] not in ('OK','EMPTY'):
                continue
            previous=records.setdefault(task['id'],entry)
            if previous['record']!=entry['record']:
                raise ValueError('conflicting versions for the same request')
    if records.keys()!=expected.keys():
        raise ValueError('missing Raw requests: '+str(sorted(expected.keys()-records.keys())[:5]))
    chunks=defaultdict(list)
    for name,entry in sorted(records.items()):
        chunks[name[:7]].append(entry)
    return chunks


def read_direct(con,r,entries):
    con.execute('''CREATE TEMP TABLE direct(stock_code VARCHAR,trade_date DATE,direct_cap DOUBLE,
                retrieved_at TIMESTAMPTZ,batch_id VARCHAR)''')
    for entry in entries:
        rec=entry['record']
        meta=r.json(dict(path=rec['manifest_path'],sha256=rec['manifest_sha256']))
        if (meta['request_key']!=rec['request_key'] or meta['params']!=entry['task']['params'] or
                meta['method']!='get_factor' or meta['frame']['rows']!=entry['rows']):
            raise ValueError('direct-cap Raw metadata differs from receipt')
        path=r.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256']))
        if not entry['rows']:
            continue
        con.read_parquet(str(path),hive_partitioning=False).create_view('raw_chunk',replace=True)
        params=meta['params']
        n,unique,wrong=con.execute("""SELECT count(*),count(DISTINCT(symbol,date)),
            count_if(symbol IS NULL OR symbol NOT IN (SELECT unnest(?)) OR date IS NULL OR
            strptime(cast(date AS VARCHAR),'%Y%m%d')::DATE NOT BETWEEN ?::DATE AND ?::DATE)
            FROM raw_chunk""",[params['symbol'],params['start_date'],params['end_date']]).fetchall()[0]
        if n!=entry['rows'] or unique!=n or wrong:
            raise ValueError('unexpected, duplicate or missing direct-cap key')
        con.execute("""INSERT INTO direct SELECT symbol,strptime(cast(date AS VARCHAR),'%Y%m%d')::DATE,
                    market_cap::DOUBLE,?::TIMESTAMPTZ,? FROM raw_chunk""",[meta['fetched_at'],rec['batch_id']])
    if con.execute('SELECT count(*)-count(DISTINCT(stock_code,trade_date)) FROM direct').fetchall()[0][0]:
        raise ValueError('overlapping direct-cap batches')


def shared(view, sources, public_files, out):
    r=view.r
    with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        v1=[str(r.file(view.month(m)['raw_characteristics'])) for m in view.panel['months']]
        con.read_parquet(v1).create_view('v1')
        fin=r.json(view.pins['finance'])
        facts=[str(r.file(r.json(s)['outputs']['terms'])) for s in fin['shards']]
        con.read_parquet(facts,union_by_name=True).create_view('terms')
        con.read_parquet(str(r.file(sources['statements']))).create_view('statement')
        filing=read(V1_EVIDENCE)
        points=[]
        for proof in filing['witnesses']:
            if proof.get('equity_doc'):
                k=proof['equity_doc']
                doc=filing['documents'][k]
                if sha256(view.output('market','public_'+k))!=doc['sha256']:
                    raise ValueError('different ordinary book filing')
                points.append((proof['symbol'],proof['equity_period'],doc['public_day'],proof['rounded_parent_cny_sha'],doc['sha256']))
        con.register('book_filings',pd.DataFrame(sorted(set(points)),columns=['stock','period','day','amount_hash','pdf_sha']))
        con.execute("""CREATE TEMP TABLE states AS SELECT DISTINCT security_id,stock_code,state_day,
            report_period,first_disclosure,kind,parent_equity,other_equity FROM v1""")
        for key in ('parent_equity','other_equity'):
            con.execute(f"""CREATE TEMP TABLE {key}_facts AS SELECT security_id,period::DATE AS period,first_used,
                reason,json_extract_string(detail,'$.public_day')::DATE AS public_day,
                json_extract_string(detail,'$.source_member') AS member,
                try_cast(json_extract_string(detail,'$.source_offset') AS BIGINT) AS row_offset
                FROM terms WHERE term='{key}'""")
        con.execute("""CREATE TEMP TABLE book_states AS SELECT s.*,
            p.public_day AS parent_day,e.public_day AS instrument_day,p.member AS parent_member,
            p.row_offset AS parent_offset,e.member AS instrument_member,e.row_offset AS instrument_offset,
            p.reason AS parent_reason,e.reason AS instrument_reason,f.a_member,f.a_offset,f.b_member,f.b_offset,
            f.stated_preferred,f.ordinary_proof,f.previous_dual_period,f.previous_dual_day,f.a_clean,
            w.pdf_sha AS filing_sha,w.day::DATE AS filing_day,
            w.pdf_sha IS NOT NULL AND w.day::DATE<s.state_day AND p.public_day<=w.day::DATE AND
            (other_equity=0 OR e.reason='missing_final_value') AND
            sha256(cast(cast(round(parent_equity,-2) AS BIGINT) AS VARCHAR))=w.amount_hash AS filing_matches,
            CASE WHEN parent_equity IS NULL THEN NULL
                 WHEN filing_matches THEN parent_equity
                 WHEN other_equity>=0 AND p.public_day IS NOT NULL AND e.public_day IS NOT NULL
                    AND greatest(p.public_day,e.public_day)<s.state_day
                    AND NOT (coalesce(f.a_clean,false) AND coalesce(f.preferred,0)>other_equity+0.01)
                     THEN parent_equity-other_equity
                 WHEN other_equity<0 AND f.a_clean AND p.public_day<s.state_day AND e.public_day<s.state_day AND
                    abs(parent_equity-other_equity-f.displayed_ordinary)<=0.01 THEN parent_equity-other_equity
                 WHEN s.kind='general_only' AND f.ordinary_proof IS NOT NULL AND p.public_day<s.state_day AND
                    e.reason='missing_final_value' AND abs(parent_equity-f.parent)<=0.01
                     THEN f.displayed_ordinary END AS signed_common,
            CASE WHEN signed_common IS NULL THEN NULL WHEN filing_matches THEN 'period_filing_reconciled'
                 WHEN other_equity<0 THEN 'reported_negative_reconciled'
                 WHEN other_equity IS NOT NULL THEN 'reported_nonordinary_amount' ELSE f.ordinary_proof END AS book_path
            FROM states s LEFT JOIN statement f ON left(s.stock_code,6)=f.symbol AND s.report_period=f.period
            LEFT JOIN book_filings w ON s.stock_code=w.stock AND s.report_period=w.period::DATE
            ASOF LEFT JOIN parent_equity_facts p ON s.security_id=p.security_id AND s.report_period=p.period
                AND s.state_day>=p.first_used
            ASOF LEFT JOIN other_equity_facts e ON s.security_id=e.security_id AND s.report_period=e.period
                AND s.state_day>=e.first_used""")
        books=out/'books.parquet'
        save(con,'FROM book_states ORDER BY security_id,state_day,kind',books)
        con.read_parquet(str(r.file(sources['anchors']))).create_view('quarter_anchor')
        con.execute("""CREATE TEMP TABLE regimes AS SELECT symbol,period AS basis_day,disclosed+1 AS usable_day,
            disclosed AS public_day,CASE WHEN a_clean THEN implied_shares END AS anchor_shares,
            coalesce(stated_preferred,false) AS preferred_flag, 'FI_T10_B_less_liabilities' AS source,
            fi_member AS member,fi_offset AS row_offset FROM quarter_anchor""")
        # 新股数与来源价格日期一一对齐。已核准事件可成为此后直接日市值的独立校验点。
        con.execute("""INSERT INTO regimes SELECT left(stock_code,6),trade_date::DATE,trade_date::DATE,
            share_public_day::DATE,total_a_shares,false,'published_share_event',source_sha,NULL FROM v1
            WHERE m_a>0 AND single_common""")
        for case in read(EVENTS)['registrations']:
            proof=(view.output('quality',case['public_output']) if case['source']=='V1_quality'
                   else r.file(public_files[case['public_output']]))
            if sha256(proof)!=case['pdf_sha256'] or case['admit_from']<=case['public_day'] or case['admit_from']<case['observed_market_day']:
                raise ValueError('different share-registration filing or decision clock')
            matched=con.execute("""SELECT total_a_shares FROM v1 WHERE stock_code=? AND trade_date=? AND total_a_shares=total_shares
                AND sha256(cast(cast(total_a_shares AS BIGINT) AS VARCHAR))=?""",
                [case['code'],case['observed_market_day'],case['ordinary_shares_after_sha256']]).fetchall()
            if len(matched)!=1:
                raise ValueError('issuer registration and frozen ordinary shares disagree')
            con.execute('INSERT INTO regimes VALUES (?,?,?,?,?,?,?,?,?)',
                [case['code'][:6],case['effective'],case['admit_from'],case['public_day'],matched[0][0],False,
                 'published_registration',case['pdf_sha256'],None])
        # 较早报告后来才公布时，不能把已确认的新股本倒换回旧股本。
        clocks=out/'market_clocks.parquet'
        save(con,"""WITH one_day AS (SELECT * FROM regimes QUALIFY row_number() OVER(
            PARTITION BY symbol,usable_day ORDER BY basis_day DESC,source DESC)=1),
            latest AS (SELECT *,max(basis_day) OVER(PARTITION BY symbol ORDER BY usable_day
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS newest FROM one_day)
            SELECT * EXCLUDE(newest) FROM latest WHERE basis_day=newest ORDER BY symbol,usable_day""",clocks)
        keys=con.execute('SELECT count(*),count(distinct(security_id,stock_code,state_day,kind)) FROM book_states').fetchall()[0]
        if keys[0]!=keys[1]:
            raise ValueError('conflicting financial states')
    return dict(books=books,market_clocks=clocks),dict(financial_states=keys[0])


def counts(con, out):
    # 两个分母由同一份日表展开。零量价分母仍保留日期、分母0和比例NULL。
    stats=[]
    for f in ('size','bp'):
        stats.extend([f'count_if(in_pool AND {f} IS NOT NULL) AS {f}_v2',
                      f'count_if(in_pool AND v1_{f} IS NOT NULL) AS {f}_v1',
                      f'count_if(in_pool AND v1_{f} IS NULL AND {f} IS NOT NULL) AS {f}_added',
                      f'count_if(in_pool AND v1_{f} IS NOT NULL AND {f} IS NULL) AS {f}_exited'])
    for name,predicate in {'both':'market_common>0 AND book_value>0',
            'only_market_missing':'market_common IS NULL AND book_value>0',
            'only_book_missing':'market_common>0 AND book_value IS NULL',
            'both_missing':'market_common IS NULL AND book_value IS NULL'}.items():
        stats.append(f'count_if(in_pool AND ({predicate})) AS {name}')
    con.execute("""CREATE TEMP VIEW pools AS SELECT *,d.pool,(d.pool='all' OR price_volume_valid) AS in_pool
        FROM result CROSS JOIN (VALUES ('all'),('price_volume')) d(pool)""")
    q='SELECT trade_date,stage,pool,count_if(in_pool) AS denominator,'+','.join(stats)+' FROM pools GROUP BY ALL ORDER BY trade_date,pool'
    save(con,q,out/'daily_coverage.parquet')
    save(con,"""SELECT pool,market_reason,book_reason,book_source,count(*) AS rows FROM pools WHERE in_pool
        GROUP BY ALL ORDER BY ALL""",out/'reasons.parquet')


def one_month(view, entries, m, shared_files, history, out):
    r=view.r
    with duckdb.connect(config={'threads':3,'memory_limit':'1400MB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        read_direct(con,r,entries)
        con.read_parquet(str(r.file(view.month(m)['raw_characteristics']))).create_view('v1')
        con.read_parquet(str(shared_files['books'])).create_view('books')
        con.read_parquet(str(shared_files['market_clocks'])).create_view('regimes')
        price=r.partition(history['monthly'][m]['base_core'],'daily_prices')
        con.read_parquet(str(price)).project('stock_code,trade_date,close,volume_shares,price_adjustment,raw_batch_id').create_view('prices')
        con.execute("""CREATE TEMP TABLE candidate AS SELECT v.security_id,v.stock_code,v.trade_date,v.feature_available_at,
            v.earliest_decision_at,v.price_volume_valid,v.stage,v.report_period,v.report_age_days,v.first_disclosure,v.kind,v.state_day,
            v.size AS v1_size,v.bp AS v1_bp,v.m_a AS witness_a,v.m_q AS witness_common,v.book_common AS witness_book,
            v.source_sha AS event_sha,v.share_public_day,v.total_a_shares,v.total_shares,v.preferred_shares,v.parent_equity,
            v.other_equity,v.plain_close,p.volume_shares,p.price_adjustment,p.raw_batch_id AS price_batch,
            d.direct_cap,d.batch_id AS cap_batch,d.retrieved_at,a.basis_day,a.usable_day AS anchor_from,a.public_day AS anchor_public,
            a.anchor_shares,a.preferred_flag,a.source AS anchor_source,a.member AS anchor_member,a.row_offset AS anchor_offset,
            b.signed_common,b.book_path,b.parent_day,b.instrument_day,b.parent_reason,b.instrument_reason,b.stated_preferred,b.a_member,
            b.a_offset,b.b_member,b.b_offset,b.parent_member,b.parent_offset,b.instrument_member,b.instrument_offset,
            b.filing_sha,b.filing_day,b.previous_dual_period,b.previous_dual_day,
            v.leverage_reason AS publication_status,
            CASE WHEN p.close=v.plain_close AND p.close>0 AND p.volume_shares>0
                 AND p.price_adjustment='pandadata_daily_unadjusted_candidate' THEN true ELSE false END fresh
            FROM v1 v LEFT JOIN direct d USING(stock_code,trade_date) LEFT JOIN prices p USING(stock_code,trade_date)
            LEFT JOIN books b ON b.security_id=v.security_id AND b.stock_code=v.stock_code AND b.state_day=v.state_day AND b.kind=v.kind
            ASOF LEFT JOIN regimes a ON left(v.stock_code,6)=a.symbol AND v.trade_date::DATE>=a.usable_day""")
        hold=read(PROTOCOL)['hold']
        tol=read(PROTOCOL)['anchor_relative_tolerance']
        con.execute("""CREATE TEMP TABLE judged AS SELECT *,
            CASE WHEN NOT (direct_cap IS NOT NULL AND isfinite(direct_cap) AND direct_cap>0) THEN 'missing_or_invalid_direct_cap'
                WHEN NOT fresh THEN 'missing_current_unadjusted_trade'
                WHEN total_shares IS NULL OR total_a_shares IS NULL OR NOT(total_shares>0 AND total_a_shares>0) THEN 'share_scope_unknown'
                WHEN total_shares<>total_a_shares OR preferred_shares IS NULL OR preferred_shares<>0 OR coalesce(preferred_flag,false)
                    OR coalesce(stated_preferred,false) OR starts_with(stock_code,'689') THEN 'special_or_unclear_share_scope'
                WHEN stock_code=? AND trade_date::DATE>?::DATE AND trade_date::DATE<=?::DATE THEN 'pending_announced_issue'
                WHEN abs(direct_cap/(plain_close*total_a_shares)-1)>? THEN 'same_day_cap_share_disagreement'
                WHEN anchor_from IS NULL THEN 'no_public_market_anchor' WHEN anchor_shares IS NULL OR anchor_shares<=0 THEN 'independent_anchor_unresolved'
                WHEN abs(direct_cap/(plain_close*anchor_shares)-1)>? THEN 'share_regime_changed_or_cap_conflict'
                ELSE 'qualified_direct_close' END AS direct_reason,
            CASE WHEN first_disclosure IS NULL OR report_period IS NULL OR first_disclosure>=trade_date::DATE
                      OR publication_status='actual_publication_conflict' THEN 'disclosure_date_missing_or_conflict'
                 WHEN report_age_days NOT BETWEEN 0 AND 250 THEN 'report_outside_250_days'
                 WHEN parent_equity IS NULL THEN 'parent_equity_missing_or_version_blocked'
                 WHEN witness_book>0 THEN 'qualified_V1_filing'
                 WHEN signed_common IS NULL THEN 'nonordinary_equity_unresolved'
                 WHEN signed_common<=0 THEN 'nonpositive_ordinary_equity'
                 ELSE 'qualified_ordinary_equity' END AS book_reason
            FROM candidate""",[hold['code'],hold['pending_public_day'],hold['known_completion_day'],
                                 read(PROTOCOL)['market_parity_relative_tolerance'],tol])
        con.execute("""CREATE TEMP VIEW amounts AS SELECT *,
            CASE WHEN direct_reason='qualified_direct_close' THEN direct_cap ELSE witness_a END AS market_a,
            CASE WHEN direct_reason='qualified_direct_close' THEN direct_cap ELSE witness_common END AS market_common,
            CASE WHEN book_reason='qualified_ordinary_equity' THEN signed_common
                 WHEN book_reason='qualified_V1_filing' THEN witness_book END AS book_value,
            CASE WHEN book_reason='qualified_V1_filing' THEN 'V1_filing' ELSE book_path END AS book_source,
            CASE WHEN direct_reason='qualified_direct_close' THEN direct_reason
                 WHEN witness_common>0 THEN 'V1_filing' ELSE direct_reason END AS market_reason,
            CASE WHEN direct_reason='qualified_direct_close' THEN 'PandaData.get_factor.market_cap'
                 WHEN witness_a>0 THEN 'V1_event_A_only_or_single' END AS size_source FROM judged""")
        con.execute('CREATE TEMP TABLE result AS SELECT *,ln(market_a) AS size,book_value/nullif(market_common,0) AS bp FROM amounts')
        raw=out/'characteristics.parquet'
        save(con,'FROM result ORDER BY '+ORDER,raw)
        standardize(con,raw,out,features=('size','bp'))
        counts(con,out)
        compare=con.execute(f"""WITH a AS (SELECT row_number() over() ord,{KEY} FROM v1),
            b AS (SELECT row_number() over() ord,{KEY} FROM read_parquet(?))
            SELECT count(*) FROM a FULL JOIN b USING(ord) WHERE a.security_id IS DISTINCT FROM b.security_id OR
            a.trade_date IS DISTINCT FROM b.trade_date OR a.stock_code IS DISTINCT FROM b.stock_code""",[str(raw)]).fetchall()[0][0]
        metrics=con.execute("""SELECT count(*) AS rows,count(DISTINCT(security_id,trade_date)) AS unique_keys,
            count(direct_cap) AS matched_direct,count_if(fresh) AS fresh,count(size) AS size,count(bp) AS bp,
            count_if(bp IS NOT NULL AND (first_disclosure>=trade_date::DATE OR report_age_days NOT BETWEEN 0 AND 250 OR
                book_value<=0 OR market_common<=0)) AS bad_book_clock,
            count_if(direct_reason='qualified_direct_close' AND (anchor_from>trade_date::DATE OR
                market_a IS DISTINCT FROM direct_cap)) AS bad_cap_clock FROM result""").df().iloc[0].to_dict()
        metrics={k:int(v) for k,v in metrics.items()}
        if compare or metrics['rows']!=metrics['unique_keys'] or metrics['bad_cap_clock'] or metrics['bad_book_clock']:
            raise ValueError('candidate, range, source or clock mismatch')
    return {name:out/(name+'.parquet') for name in ('characteristics','daily_coverage','reasons','parameters','style_exposures')},metrics


def build(settings):
    view=StyleReview(settings)
    pins=read(PINS)
    r=view.r
    src=r.json(pins['sources'])
    if src['dependencies']['protocol']!=sha256(PROTOCOL) or src['dependencies']['parent']!=view.pins['panel']:
        raise ValueError('financial source dependencies changed')
    public=r.json(pins['public_filings'])['outputs']
    deps=dict(parent=view.pins['panel'],sources=pins['sources'],collections=pins['collections'],public_filings=pins['public_filings'],
              V1_market=view.pins['market'],V1_quality=view.pins['quality'],protocol=sha256(PROTOCOL),
              events=sha256(EVENTS),book_filings=sha256(V1_EVIDENCE),implementation=sha256(Path(__file__)),reader=sha256(Path(__file__).with_name('style_cap_sources.py')))
    root=settings.mart/NAMESPACE/fingerprint(deps)
    chunks=raw_records(view,pins)
    history=r.json(view.panel['dependencies']['quantity']['acceptance'])
    with exclusive_file_lock(settings.state/'style-cap-panel-v2.lock'):
        s=checkpoint(settings,r,root/'shared',deps,lambda out:shared(view,src['outputs'],public,out))
        paths={k:r.file(p) for k,p in s['outputs'].items()}
        parts={}
        totals=defaultdict(int)
        for m in sorted(view.panel['months']):
            folder=root/'months'/m
            part=checkpoint(settings,r,folder,dict(run=fingerprint(deps),month=view.panel['months'][m]),
                            lambda out:one_month(view,chunks[m],m,paths,history,out))
            for k,val in part['statistics'].items():
                if k!='seconds': totals[k]+=val
            parts[m]=file_reference(settings,folder/'manifest.json')
            if m.endswith('-01'): print('panel',m,part['statistics']['size'],part['statistics']['bp'],flush=True)
        if len(parts)!=70 or totals['rows']!=view.panel['statistics']['rows']:
            raise ValueError('wrong frozen denominator')
        manifest=root/'manifest.json'
        if not manifest.exists():
            json_new(manifest,dict(dependencies=deps,months=parts,statistics=dict(totals),shared=file_reference(settings,root/'shared/manifest.json'),
                                   created_at=utc_now(),historical_receipt_verified=False))
        if read(manifest)['months']!=parts: raise ValueError('published months differ')
        return file_reference(settings,manifest)
