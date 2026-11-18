"""冻结月度历史身份分母，发布三表候选输入和同日市值的用途级诊断。"""
from itertools import batched
from pathlib import Path
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .cross_storage import read_core_reference
from .early_financial_archive import FIELDS, archives, quarters_for, validated_rows
from .financial_collection import HistoricalScope
from .financial_exploration import inputs
from .financial_filing_subjects import read
from .history_plan import validate_core_evidence
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference, immutable_report
from .reference_data import collect
from .style_cap_sources import request as cap_request


METRICS=('identity_days','positive_cap','missing_cap','invalid_cap','identity_unverified','recent_report',
         'three_statements','balance_checked','balance_failed','same_day_conflict',
         *[f+'_available' for f in FIELDS])


def monthly_caps(settings,reader,codes,start,stop):
    tasks=[cap_request(f'cap_{i}',group,start,stop) for i,group in enumerate(batched(sorted(codes),800))]
    sample=sorted(codes)[::max(2,len(codes)//12)][:12]
    if len(sample)<len(codes):
        tasks.append(cap_request('cap_crosscheck',sample,start,stop))
    collection=collect(settings,tasks,progress=lambda _:None)
    ref=file_reference(settings,collection)
    entries=reader.json(ref)
    if entries['plan_sha256']!=sha256(collection.with_name('request_plan.json')):
        raise ValueError('early_cap_request_plan_mismatch')
    frames=[]
    audit=None
    for task,item in zip(tasks,entries['results'],strict=True):
        raw,meta=validated_rows(reader,task,item)
        if raw.empty:
            if task['id']=='cap_crosscheck':
                audit=pd.DataFrame(columns=['stock_code','trade_date','market_cap'])
            continue
        frame=raw[['symbol','date','market_cap']].rename(columns={'symbol':'stock_code'}).copy()
        frame['trade_date']=pd.to_datetime(frame.date.astype(str),format='mixed',errors='raise').dt.normalize()
        if not frame.stock_code.isin(task['params']['symbol']).all() or not frame.trade_date.between(start,stop).all():
            raise ValueError('early_market_cap_outside_requested_keys')
        frame['market_cap']=pd.to_numeric(frame.market_cap,errors='raise')
        frame['cap_retrieved_at']=pd.Timestamp(meta['fetched_at'])
        frame['cap_batch_id']=meta['batch_id']
        if task['id']=='cap_crosscheck':
            audit=frame[['stock_code','trade_date','market_cap']]
        else:
            frames.append(frame.drop(columns='date'))
    caps=pd.concat(frames,ignore_index=True) if frames else pd.DataFrame(columns=[
              'stock_code','trade_date','market_cap','cap_retrieved_at','cap_batch_id'])
    if caps[['stock_code','trade_date']].isna().any().any() or caps.duplicated(['stock_code','trade_date']).any():
        raise ValueError('early_market_cap_duplicate_keys')
    if audit is not None:
        cols=['stock_code','trade_date','market_cap']
        a=caps.loc[caps.stock_code.isin(sample),cols].sort_values(cols[:2]).reset_index(drop=True)
        b=audit.sort_values(cols[:2]).reset_index(drop=True)
        pd.testing.assert_frame_equal(a,b,check_dtype=False,check_exact=True)
    return ref,caps


def coverage(pool,caps,versions):
    """按次日可用、报告期优先选一组披露。当前历史采集只衡量来源覆盖。"""
    if (pool[['stock_code','security_id','trade_date']].isna().any().any() or
            any(pool.duplicated([key,'trade_date']).any() for key in ('stock_code','security_id'))
            or pool.groupby('stock_code').security_id.nunique().gt(1).any()):
        raise ValueError('early_core_has_ambiguous_identity_days')
    pool=pool.merge(caps,on=['stock_code','trade_date'],how='left',validate='one_to_one')
    versions=versions.copy()
    versions['report_end']=pd.PeriodIndex(versions.report_period,freq='Q').end_time.normalize()
    # 同日同一科目有多个值或同时返回空值和非空值，该科目保留未知。
    checks={k:f'(count(DISTINCT {k})>1 OR count({k}) BETWEEN 1 AND count(*)-1)' for k in FIELDS}
    columns=', '.join(f'CASE WHEN NOT {checks[k]} THEN max({k}) END AS {k}' for k in FIELDS)
    conflict=' OR '.join(checks.values())
    with duckdb.connect(config={'threads':2,'memory_limit':'768MB'}) as con:
        detail=con.execute(f"""
            WITH filing AS (
                SELECT stock_code,security_id,report_period,report_end,announced_on,
                       min(retrieved_at) AS first_retrieved_at,max(retrieved_at) AS last_retrieved_at,
                       count(*) AS version_rows, ({conflict}) AS same_day_conflict,{columns}
                FROM versions GROUP BY stock_code,security_id,report_period,report_end,announced_on
            )
            SELECT p.*, f.* EXCLUDE(stock_code,security_id)
            FROM pool p LEFT JOIN filing f ON p.stock_code=f.stock_code AND p.security_id=f.security_id
                AND NOT p.identity_unverified AND f.announced_on<p.trade_date
                AND f.report_end BETWEEN p.trade_date-INTERVAL 250 DAY AND p.trade_date
            QUALIFY row_number() OVER (PARTITION BY p.security_id,p.trade_date
                                       ORDER BY f.report_end DESC NULLS LAST,f.announced_on DESC NULLS LAST)=1
            ORDER BY p.trade_date,p.security_id
        """).df()
    if len(detail)!=len(pool):
        raise ValueError('early_financial_denominator_changed')
    metrics=detail[['trade_date','identity_unverified']].copy()
    metrics['identity_days']=1
    cap=pd.to_numeric(detail.market_cap,errors='raise')
    metrics['positive_cap']=np.isfinite(cap)&cap.gt(0)
    metrics['missing_cap']=cap.isna()
    metrics['invalid_cap']=cap.notna()&~metrics.positive_cap
    metrics['recent_report']=detail.report_period.notna()
    metrics['same_day_conflict']=detail.same_day_conflict.eq(True).fillna(False)
    for k in FIELDS:
        metrics[k+'_available']=detail[k].notna()
    metrics['three_statements']=detail[['parent_profit','net_profit','operating_cashflow','total_assets','parent_equity']].notna().all(axis=1)
    delta=detail.total_assets-detail.total_liabilities-detail.total_equity
    metrics['balance_checked']=delta.notna()
    metrics['balance_failed']=metrics.balance_checked & delta.abs().gt(.031)
    daily=metrics.groupby('trade_date')[list(METRICS)].sum().astype('int64').reset_index()
    return detail,daily


class Recovery:
    def __init__(self,settings):
        self.settings=settings
        _,release,self.reader,self.strict,self.parts,_,_=inputs(settings)
        self.strict_ref=release['core']
        self.ids=HistoricalScope(settings).identities.set_index('stock_code').security_id
        self.code=dict(protocol=sha256(__file__),archive_protocol=sha256(Path(__file__).with_name('early_financial_archive.py')))

    def month(self,core):
        settings,reader=self.settings,self.reader
        quality=validate_core_evidence(settings,core)
        tables,_=read_core_reference(settings,core)
        pool=tables['universe'][['stock_code','security_id','trade_date','identity_warning']].copy()
        later_id=pool.stock_code.map(self.ids)
        pool['identity_unverified']=pool.identity_warning.fillna(True)|(later_id.notna()&later_id.ne(pool.security_id))
        pool['financial_identity_scope']=np.where(later_id.eq(pool.security_id),'matches_frozen_identity',
                                  np.where(later_id.isna(),'early_month_code_only','conflicting_identity'))
        pool=pool.drop(columns='identity_warning')
        if len(pool)!=quality['expected_security_days']:
            raise ValueError('reported_history_denominator_mismatch')
        period=core['period']
        start,stop=[str(d.date()) for d in (pool.trade_date.min(),pool.trade_date.max())]
        quarters=quarters_for(period,stop)
        codes=sorted(set(pool.stock_code))
        identities=pool[['stock_code','security_id']].drop_duplicates()
        if identities.stock_code.duplicated().any():
            raise ValueError('ambiguous_early_code_in_month')
        mapping=identities.set_index('stock_code').security_id
        # 严格冻结长档必须代码与稳定身份相同，才能免重复查询。
        strict_codes=mapping.index[mapping.eq(mapping.index.to_series().map(self.ids))].tolist()
        deps=dict(period=period,core=core['manifest'],quality=core['quality'],frozen_financial=self.strict_ref,
                  **self.code)
        folder=settings.reports/'early_financial_inputs_v2'/fingerprint(deps)
        folder.mkdir(parents=True,exist_ok=True)
        dest=folder/'manifest.json'
        with exclusive_file_lock(folder/'write.lock'):
            if dest.exists():
                saved=reader.json(file_reference(settings,dest))
                if saved['dependencies']!=deps:
                    raise ValueError('early_financial_manifest_version_mismatch')
                for ref in saved['outputs'].values():
                    reader.file(ref)
                return dest
            cap_ref,caps=monthly_caps(settings,reader,codes,start,stop)
            archive=archives(settings,reader,codes,strict_codes,quarters,self.strict['first'])
            parts=[str(reader.file(reader.json(ref)['data'])) for ref in archive]
            columns='stock_code,security_id,report_period,announced_on,if_adjusted,retrieved_at,raw_batch_id,raw_ordinal,'+','.join(FIELDS)
            with duckdb.connect() as con:
                params=[self.parts,strict_codes,quarters,stop]
                old=con.execute('SELECT '+columns+' FROM read_parquet(?) WHERE stock_code IN (SELECT unnest(?))'
                    ' AND report_period IN (SELECT unnest(?)) AND announced_on<=?::DATE',params).df()
                early=con.execute('SELECT * FROM read_parquet(?) WHERE stock_code IN (SELECT unnest(?))'
                    ' AND report_period IN (SELECT unnest(?)) AND announced_on<=?::DATE',
                    [parts,codes,quarters,stop]).df() if parts else pd.DataFrame()
            if not early.empty:
                # 一个共用分片还可能含别的月份的代码；同一公司同一报告期只采用一个来源。
                early=early.loc[~(early.stock_code.isin(strict_codes)&early.report_period.ge(self.strict['first']))].copy()
                early['security_id']=early.stock_code.map(mapping)
            versions=pd.concat([old,early[old.columns]],ignore_index=True) if not early.empty else old
            if versions.duplicated(['raw_batch_id','raw_ordinal']).any():
                raise ValueError('duplicate_raw_statement_ordinals')
            if not versions.empty and (versions.retrieved_at.isna().any() or versions.announced_on.isna().any()):
                raise ValueError('missing_disclosure_or_actual_receipt_clock')
            detail,daily=coverage(pool,caps,versions)
            run=folder/uuid4().hex
            run.mkdir()
            outputs={}
            for name,frame in [('daily',daily),('identity_days',detail),('versions',versions)]:
                target=run/(name+'.parquet')
                parquet_new(frame,target)
                outputs[name]=file_reference(settings,target)
            if (self.code['protocol']!=sha256(__file__) or
                    self.code['archive_protocol']!=sha256(Path(__file__).with_name('early_financial_archive.py'))):
                raise ValueError('early_financial_code_changed_during_run')
            json_new(dest,dict(kind='early_financial_inputs_v2',dependencies=deps,period=period,quarters=quarters,
                     cap_collection=cap_ref,statement_archives=archive,outputs=outputs,research_ready=False,
                     summary={k:int(daily[k].sum()) for k in METRICS},days=len(daily),securities=len(codes),
                     versions=len(versions),strict_versions=len(old),additional_versions=len(early),
                     historical_measure='dated_supplier_disclosure_source_coverage',
                     receipt_range=[str(versions.retrieved_at.min()),str(versions.retrieved_at.max())] if len(versions) else []))
            return dest


def process_months(settings,checkpoint,stage,*,on_month=print):
    worker=Recovery(settings)
    snap=worker.reader.json(checkpoint)
    if snap['kind']!='early_history_progress_v1' or snap['research_ready'] is not False:
        raise ValueError('unverified_early_history_checkpoint')
    selected=[(m,v['core_reference']) for m,v in sorted(snap['months'].items())
              if stage<=int(m[:4])<=stage+2 and v['state'] in ('COMPLETED','REUSED')]
    expected=[str(m) for m in pd.period_range(f'{stage}-01',periods=36,freq='M')]
    results={}
    publication=None
    def publish():
        report=dict(kind='early_financial_stage_v2',stage=stage,checkpoint=checkpoint,history_id=snap['history_id'],
                    months=results,pending=[p for p in expected if p not in results],research_ready=False)
        return file_reference(settings,immutable_report(settings,'early_financial_stage',report))
    for month,core in selected:
        if core['period']!=month:
            raise ValueError('checkpoint_core_month_conflict')
        results[month]=file_reference(settings,worker.month(core))
        publication=publish()
        on_month(f'{month} {publication["path"]} {publication["sha256"]}',flush=True)
    return publication or publish()
