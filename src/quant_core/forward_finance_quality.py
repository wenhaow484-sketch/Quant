"""Validate each financial input against the point-date disclosure and receipt evidence."""
import hashlib
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .experiment_runner import key_bytes
from .financial_collection import multiset, normalized
from .frozen_source import implementation_record
from .forward_finance_inputs import (FIELDS, KEYS, cap_frame, crosscheck_requests, finance_requests, finance_root,
                                    price_crosscheck, read_collection)
from .lab_data import save_frame
from .infra.artifacts import json_new
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .prediction_archive import actual_now, aware, MissedDecision
from .infra.publication import PublicationReader
from .reference_quality import check_keys
from .target_recovery_panel import load_month


def receipt_frames(reader, receipt, codes):
    day = receipt['signal']
    filings, witnesses, disclosures, caps, times = [], [], [], [], []
    for task,raw,row in read_collection(reader,receipt['collection'],finance_requests(codes,day)):
        times.append(aware(row['fetched_at']))
        method = task['method']
        if method == 'get_factor':
            caps.append(cap_frame(raw,task,row))
        elif method == 'get_fina_reports':
            frame = normalized(raw,task)
            if task['params']['fields'] == FIELDS:
                filings.append(frame.assign(batch_id=row['record']['batch_id'], received_at=times[-1]))
            else:
                witnesses.append(frame)
        else:
            if not raw.empty and not raw.symbol.isin(task['params']['symbol']).all():
                raise ValueError('disclosure_outside_scope')
            disclosures.append(raw.assign(batch_id=row['record']['batch_id'], received_at=times[-1]))
    reports = pd.concat(filings,ignore_index=True)
    if multiset(reports,KEYS) != multiset(pd.concat(witnesses),KEYS):
        raise ValueError('financial_version_keys_disagree')
    return reports, pd.concat(disclosures,ignore_index=True), pd.concat(caps,ignore_index=True), times


def validate_caps(day, original, ranged, repeat, audit_codes):
    key = ['stock_code','cap_day']
    for f in (original,ranged,repeat):
        check_keys(f,key)
    current = pd.Timestamp(day)
    def at(f):
        return f.loc[f.cap_day.eq(current)].set_index('stock_code').sort_index()
    a,b,c = (at(f) for f in (original,ranged,repeat))
    shared = a.index.intersection(b.index)
    np.testing.assert_allclose(a.loc[shared,'market_cap'].to_numpy(float),
                               b.loc[shared,'market_cap'].to_numpy(float),rtol=1e-10,atol=0,equal_nan=True)
    sample = b.index.intersection(audit_codes)
    if set(c.index)!=set(sample):
        raise ValueError('cap_repeat_population_differs')
    np.testing.assert_allclose(b.loc[sample,'market_cap'].to_numpy(float),c.loc[sample,'market_cap'].to_numpy(float),
                               rtol=1e-10,atol=0,equal_nan=True)
    union = pd.concat([b,a.loc[~a.index.isin(b.index)]])
    union['market_cap'] = pd.to_numeric(union.market_cap).where(lambda v:np.isfinite(v)&v.gt(0))
    last = ranged.cap_day.max() if len(ranged) else pd.NaT
    verified=pd.to_numeric(c.loc[sample,'market_cap'])
    return union.reset_index(), dict(single_day=len(a),range_day=len(b),independent_samples=int((np.isfinite(verified)&verified.gt(0)).sum()),
                                     last_range_date=None if pd.isna(last) else str(last.date()))


def dated_values(population, filings, disclosures, anchor, day, statements=None, *, confirm_ep_annual_date=False):
    """公告次日起用。保留逐科目冲突、已核准普通权益与归母 TTM 的组成版本。"""
    day = pd.Timestamp(day)
    reports = filings.rename(columns={'symbol':'stock_code',FIELDS[-2]:'profit',FIELDS[-1]:'equity'}).copy()
    for field in ('profit','equity'):
        reports[field]=pd.to_numeric(reports[field],errors='raise')
        if np.isinf(reports[field]).any():
            raise ValueError('nonfinite_report_amount')
    reports['published'] = pd.to_datetime(reports.date,format='%Y%m%d')
    reports = reports.loc[reports.published.lt(day)]
    names = ['stock_code','quarter']
    dates = disclosures.rename(columns={'symbol':'stock_code'}).dropna(subset=['actual_disclosure_date','end_date']).copy()
    endpoints=pd.to_datetime(dates.end_date,format='%Y%m%d')
    if not endpoints.dt.is_quarter_end.all():
        raise ValueError('nonquarter_disclosure_scope')
    dates['quarter'] = endpoints.dt.to_period('Q').astype(str).str.lower()
    dates['official_day'] = pd.to_datetime(dates.actual_disclosure_date,format='%Y%m%d')
    if confirm_ep_annual_date:
        reported_periods = pd.MultiIndex.from_frame(dates[names])
    dates = dates.loc[dates.official_day.lt(day)].groupby(names).official_day.agg(['min','nunique'])
    dates = dates['min'].where(dates['nunique'].eq(1)).rename('official_day')
    group = reports.groupby(names)
    versions = group.published.agg(['min','max']).rename(columns={'min':'first','max':'version'})
    newest = reports.merge(versions.version.rename('published'),on=names+['published'])
    for field in ('profit','equity'):
        values = newest.groupby(names)[field].agg(['first','nunique','count','size'])
        valid = values['count'].eq(values['size']) & values['nunique'].eq(1)
        versions[field] = values['first'].where(valid)
        versions[field+'_constant'] = group[field].nunique(dropna=False).eq(1)
    versions = versions.join(dates, how='outer')
    versions['clock_ok'] = versions['first'].eq(versions.official_day) & versions['first'].notna()
    # A disclosed later quarter must not silently fall back to a previous period.
    periods = versions.reset_index().groupby('stock_code').quarter.max()
    base = population.merge(periods.rename('quarter'),on='stock_code',how='left',validate='one_to_one')
    base = base.join(versions, on=names)
    anchor_cols=['security_id','stock_code','trade_date','report_period','first_disclosure',
                 'parent_profit_ttm_cny','parent_equity_end_cny','ordinary_book_cny']
    base = base.merge(anchor[anchor_cols].rename(columns={'trade_date':'anchor_day','report_period':'anchor_period'}),
                      on=['security_id','stock_code'],how='left',validate='one_to_one')
    parsed = pd.PeriodIndex(base.quarter.astype('string').str.upper(),freq='Q')
    period_end = parsed.end_time.normalize()
    age = (day-period_end).days
    timely = base.clock_ok.eq(True) & (age>=0) & (age<=250)
    same = timely & base.anchor_period.eq(period_end) & base.first_disclosure.eq(base.official_day)
    agreed_parent = np.isclose(base.equity,base.parent_equity_end_cny,rtol=1e-10,atol=.011)
    # The published ordinary-equity worksheet already proves shareholder scope.
    # Some approved worksheets contain ordinary equity but no separate parent-equity cell.
    book_ok = same & base.version.lt(base.anchor_day) & (base.parent_equity_end_cny.isna() | agreed_parent)
    base['ordinary_book'] = base.ordinary_book_cny.where(book_ok)
    base['bp_state'] = np.where(base.ordinary_book.notna(),'verified_ordinary_book',
                                np.where(timely,'ordinary_book_version_unverified','disclosure_clock_or_age'))
    if statements is not None:
        base['issuer'] = base.stock_code.str[:6]
        base = base.join(statements.set_index(['issuer','quarter']),on=['issuer','quarter'])
        source_ok = (timely & base.anchor_day.notna() & base.official_day.eq(base.csmar_disclosed)
                     & base.version.eq(base.official_day)
                     & np.isclose(base.equity,base.csmar_parent,rtol=1e-10,atol=.011))
        additional = base.ordinary_book.isna() & source_ok & base.csmar_book.notna()
        base.loc[additional,'ordinary_book'] = base.loc[additional,'csmar_book']
        base.loc[additional,'bp_state'] = 'same_edition_csmar_ordinary_book'
    annual = base.quarter.astype('string').str.endswith('q4',na=False)
    year = pd.Series(parsed.year,index=base.index)-1
    base['annual_q'] = year.astype(str)+'q4'
    base['prior_q'] = (parsed-4).astype(str).str.lower()
    for key in ('annual','prior'):
        part = versions[['profit','profit_constant','version','clock_ok']].add_prefix(key+'_')
        base = base.join(part,on=['stock_code',key+'_q'])
    if confirm_ep_annual_date:
        # EP 的年报可为主报告或上一年全年。只补没有实际公告日记录的公司年度。
        annual_period = base.quarter.where(annual, base.annual_q)
        annual_keys = pd.MultiIndex.from_arrays([base.stock_code, annual_period])
        first_version = versions['first'].reindex(annual_keys).set_axis(base.index)
        issuer = base.stock_code.str[:6]
        statement_keys = pd.MultiIndex.from_arrays([issuer, annual_period])
        local_day = statements.set_index(['issuer','quarter']).csmar_disclosed.reindex(statement_keys).set_axis(base.index)
        identity = base.security_id.fillna('')
        listing = pd.to_datetime(identity.str.extract(r'@(\d{8})$')[0], format='%Y%m%d')
        year_end = pd.to_datetime(annual_period.str[:4] + '1231', format='%Y%m%d', errors='coerce')
        listed_identity = identity.str.split('@').str[0].eq(base.stock_code) & listing.le(year_end)
        same_issuer = (identity.eq(base.stock_code) | listed_identity) & ~issuer.duplicated(keep=False)
        confirmed = (~annual_keys.isin(reported_periods) & same_issuer & local_day.eq(first_version)
                     & local_day.ge(year_end) & local_day.lt(day))
        base['ep_annual_csmar_date'] = local_day.where(confirmed)
        main_annual = annual & confirmed
        ep_day = base.official_day.where(~main_annual, local_day)
        timely |= main_annual & (age >= 0) & (age <= 250)
        same = timely & base.anchor_period.eq(period_end) & base.first_disclosure.eq(ep_day)
        base.loc[~annual & confirmed,'annual_clock_ok'] = True
    ttm = base.profit.where(annual,base.profit+base.annual_profit-base.prior_profit)
    clocks = timely & (annual | (base.annual_clock_ok.eq(True) & base.prior_clock_ok.eq(True)))
    unambiguous = base.profit_constant.eq(True) & (annual | (base.annual_profit_constant.eq(True) & base.prior_profit_constant.eq(True)))
    matches_anchor = (same & base.version.lt(base.anchor_day)
                      & (annual | (base.annual_version.lt(base.anchor_day) & base.prior_version.lt(base.anchor_day)))
                      & np.isclose(ttm,base.parent_profit_ttm_cny,rtol=1e-10,atol=.035))
    base['parent_ttm'] = ttm.where(clocks & (unambiguous | matches_anchor))
    base['ep_state'] = np.where(base.parent_ttm.notna(),'verified_parent_ttm',
                                np.where(clocks,'component_missing_or_revised','disclosure_clock_or_age'))
    return base


def latest_review(settings, day):
    folder = finance_root(settings)/'reviews'/day
    files = list(folder.glob('*/result.json'))
    if not files:
        return None
    path=max(files,key=lambda p:p.parent.name)
    return file_reference(settings,path)


def review_inputs(settings, receipt_ref, *, refresh_caps=True):
    reader = PublicationReader(settings)
    receipt = reader.json(receipt_ref)
    day = receipt['signal']
    root = finance_root(settings)/'reviews'/day
    with exclusive_file_lock(root/'review.lock'):
        prior = latest_review(settings,day)
        deadline = aware(receipt['deadline'])
        if prior and (reader.json(prior)['ready'] or aware(actual_now())>=deadline):
            return prior
        stamp = aware(actual_now()).strftime('%Y%m%dT%H%M%S%f')
        folder = root/(stamp+'-'+uuid4().hex[:8])
        folder.mkdir(parents=True)
        snap = reader.json(receipt['momentum_snapshot'])
        with duckdb.connect() as con:
            population = con.read_parquet(str(reader.file(snap['candidates']))).df()
        fund,dates,primary,times = receipt_frames(reader,receipt,population.stock_code)
        requests=crosscheck_requests(population.stock_code,snap['calendar_dates'],day)
        cross = reader.json(prior)['cap_crosscheck'] if prior and not refresh_caps else price_crosscheck(settings,requests,folder)
        prices, repeat, sample_codes = [], None, None
        for task,raw,row in read_collection(reader,cross,requests):
            frame = cap_frame(raw,task,row)
            times.append(aware(row['fetched_at']))
            if task['id']=='repeat':
                repeat,sample_codes=frame,task['params']['symbol']
            else:
                prices.append(frame)
        caps, diagnostics = validate_caps(day,primary,pd.concat(prices,ignore_index=True),repeat,sample_codes)
        diagnostics['range_batches']=len(prices)
        diagnostics['same_day_batches']=sum(bool(f.cap_day.eq(pd.Timestamp(day)).any()) for f in prices)
        release = json.loads((PROJECT_ROOT/'config/target_recovery_release_v1.json').read_bytes())
        partitions = reader.json(reader.json(release['panel'])['outputs']['months'])
        month = max(m for m in partitions if m<=day[:7])
        prior_amounts = load_month(settings,month,view='financial_inputs')
        last = prior_amounts.loc[prior_amounts.trade_date.lt(pd.Timestamp(day))].trade_date.max()
        anchor = prior_amounts.loc[prior_amounts.trade_date.eq(last)]
        source = json.loads((PROJECT_ROOT/'config/style_cap_release_v2.json').read_bytes())['sources']
        statements = reader.json(source)['outputs']['statements']
        with duckdb.connect() as con:
            books=con.execute("""SELECT symbol AS issuer,lower(strftime(period,'%Y')||'q'||quarter(period)) AS quarter,
                 disclosed AS csmar_disclosed, parent::DOUBLE AS csmar_parent,a_member,a_offset,
                 CASE WHEN ordinary_proof IS NOT NULL THEN parent
                      WHEN instruments>=0 AND coalesce(preferred,0)<=instruments+.01
                         AND abs(parent-instruments-displayed_ordinary)<=.01 THEN parent-instruments
                 END::DOUBLE AS csmar_book FROM read_parquet(?)
                 WHERE a_clean AND choices=1 AND disclosed IS NOT NULL AND disclosed<?::DATE""",
                 [str(reader.file(statements)),day]).df()
        check_keys(books,['issuer','quarter'])
        frame = dated_values(population,fund,dates,anchor,day,books)
        frame = frame.merge(caps,how='left',on='stock_code',validate='one_to_one')
        frame['bp'] = frame.ordinary_book / frame.market_cap
        frame['ep'] = frame.parent_ttm / frame.market_cap
        if len(frame)!=receipt['candidates'] or np.isinf(frame[['bp','ep']]).any().any():
            raise ValueError('invalid_five_factor_population')
        if hashlib.sha256(key_bytes(frame)).hexdigest()!=receipt['candidate_keys_sha256']:
            raise ValueError('finance_candidate_keys_changed')
        evidence_rows=save_frame(settings,folder,'candidates',frame)
        version_rows=save_frame(settings,folder,'filings',fund)
        actual_dates=save_frame(settings,folder,'disclosures',dates)
        implementation=implementation_record(('forward_finance_inputs.py','forward_finance_quality.py','target_recovery_panel.py'))
        completed = aware(actual_now())
        if min(times)<pd.Timestamp(day,tz='Asia/Shanghai')+pd.Timedelta(hours=15) or max(times)>completed:
            raise ValueError('invalid_actual_finance_receipt_clock')
        counts = {k:int(frame[k].notna().sum()) for k in ('ordinary_book','parent_ttm','market_cap','bp','ep')}
        issues=[]
        if not counts['market_cap']: issues.append('same_day_market_cap_missing')
        elif diagnostics['same_day_batches']!=len(prices): issues.append('incomplete_market_cap_batches')
        if not diagnostics['independent_samples']: issues.append('same_day_cap_crosscheck_missing')
        if not counts['ordinary_book']: issues.append('ordinary_book_evidence_missing')
        if not counts['parent_ttm']: issues.append('parent_ttm_evidence_missing')
        if not counts['bp'] or not counts['ep']: issues.append('no_verified_five_factor_cross_section')
        elif min(frame.bp.nunique(),frame.ep.nunique())<2: issues.append('financial_ranking_unavailable')
        if completed>=deadline: issues.append('late')
        result=dict(kind='forward_finance_review_v1',signal=day,
            decision=receipt['decision'],deadline=receipt['deadline'],input_receipt=receipt_ref,cap_crosscheck=cross,
            anchor_panel=release['panel'],anchor_month=partitions[month],anchor_day=str(last.date()),statements=statements,
            candidates=len(frame),candidate_keys_sha256=receipt['candidate_keys_sha256'],
            candidate_rows=evidence_rows,versions=version_rows,implementation=implementation,
            disclosure_dates=actual_dates,counts=counts,cap_checks=diagnostics,
            received_at=max(times).isoformat(),checked_at=completed.isoformat(),issues=issues,ready=not issues)
        def still_on_time():
            if aware(actual_now())>=deadline:
                raise MissedDecision('finance_review_late')
        dest=folder/'result.json'
        try:
            json_new(dest,result,before_publish=still_on_time if result['ready'] else None)
        except MissedDecision:
            json_new(dest,result | dict(issues=['late'],ready=False))
        return file_reference(settings,dest)
