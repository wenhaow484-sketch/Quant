"""限定用途的股份/报价事件验证，历史行业仅检查已冻结样本。"""
from datetime import date
from hashlib import sha256 as hash_bytes
from math import isfinite, log
from pathlib import Path

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_sector_release import open_release
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .reference_quality import read_raw
from .replay_inputs import FrozenReader
from .style_finance import NAMESPACE, PROTOCOL, REF

EVIDENCE = PROJECT_ROOT/'config/style_share_evidence_v1.json'


def value_digest(value):
    return hash_bytes(str(int(value)).encode('ascii')).hexdigest()


def eligible_cap(price, shares, *, signal, quote_day, effective, known, until, plain=True):
    if (not plain or quote_day!=signal or not effective<=signal<=until or known>signal or
            any(v is None or not isfinite(v) or v<=0 for v in (price,shares))):
        return None
    return price*shares


def common_value(price, total_common, parent, noncommon, *, rights, kind):
    """分子调整须有单独证据；A/H每股权利可比才允许使用A股报价代理。"""
    if not rights or any(v is None or not isfinite(v) for v in (price,total_common,parent,noncommon)):
        return None
    if price<=0 or total_common<=0 or noncommon<0 or (kind=='bp' and parent-noncommon<=0):
        return None
    return (parent-noncommon)/(price*total_common)


def select_packages(con, cfg):
    cases = [dict(stock_code=s,day=d,reason=k,stratum='targeted') for s,d,k in cfg['targets']]
    for day in cfg['dates']:
        for board,prefix in cfg['boards'].items():
            rec = con.execute("""SELECT stock_code FROM keys WHERE trade_date=? AND starts_with(stock_code,?)
                ORDER BY sha256(? || '|' || ? || '|' || stock_code),stock_code LIMIT 1""",
                [day,prefix,cfg['ordinary_seed'],day]).fetchall()
            cases.append(dict(stock_code=rec[0][0] if rec else None,day=day,reason=board,stratum='seeded_board_year'))
    return cases


def accepted_witness(row, data, documents):
    day = date.fromisoformat(row['day'])
    if len(data)!=1:
        return 'missing_or_duplicate_market_key'
    quote = data.iloc[0]
    shares = quote.total_a_shares
    if pd.isna(shares) or not float(shares).is_integer() or value_digest(shares)!=row['share_sha']:
        return 'official_share_amount_disagrees'
    if pd.isna(quote.close) or pd.isna(quote.core_close) or quote.close!=quote.core_close:
        return 'raw_unadjusted_close_absent_or_conflict'
    known = date.fromisoformat(documents[row['share_doc']]['public_day'])
    cap = eligible_cap(quote.core_close,shares,signal=day,quote_day=quote.trade_date.date(),
                       effective=day,known=known,until=day)
    if cap is None:
        return 'wrong_close_effective_or_public_clock'
    return 'event_verified_reconstruction'


def industry_checks(reader):
    rows = []
    for ref in read(PROJECT_ROOT/'config/research_reference_v1.json')['audit_collections']:
        for entry in reader.json(ref)['results']:
            task = entry['task']
            if not task['id'].startswith('industry_'):
                continue
            row = dict(id=task['id'],status=entry['status'],query=task.get('params'),rows=entry.get('rows',0))
            if entry.get('record') and task['id'] not in ('industry_all_current','industry_definitions'):
                frame,_ = read_raw(reader,entry['record'])
                row.update(fields=list(frame),with_in=int(frame.in_date.notna().sum()) if 'in_date' in frame else None,
                           with_out=int(frame.out_date.notna().sum()) if 'out_date' in frame else None,
                           received=entry['fetched_at'])
            rows.append(row)
    return rows


def audit(settings, documents_folder, ifind_folder):
    reader = FrozenReader(settings)
    cfg, ev = read(PROTOCOL), read(EVIDENCE)
    official_files = {k:Path(documents_folder)/(k+'.pdf') for k in ev['documents']}
    for k,path in official_files.items():
        if sha256(path)!=ev['documents'][k]['sha256']:
            raise ValueError('official evidence hash mismatch '+k)
    probe = {k:read(Path(ifind_folder)/(k+'.json')) for k in ('policy','check')}
    calls = len((Path(ifind_folder)/'requests.jsonl').read_bytes().splitlines())
    if calls+len(official_files)>cfg['audit']['api_cap']:
        raise ValueError('bounded data request budget exceeded')
    reference = read(REF)['dataset']
    ref = reader.json(reference)
    _,months,_ = open_release(settings)
    reference_plan = read(PROJECT_ROOT/'config/research_reference_v1.json')
    accepted = reader.json(reference_plan['inputs']['acceptance'])
    deps = dict(protocol=sha256(PROTOCOL),implementation=sha256(Path(__file__)),evidence=sha256(EVIDENCE),
                industry=reference_plan['audit_collections'],reference=reference,
                inputs=reference_plan['inputs']['acceptance'],ifind_digest=fingerprint(probe),calls=calls)
    root = settings.reports/NAMESPACE/'market'/fingerprint(deps)
    def produce(out):
        outputs = {}
        for key,path in official_files.items():
            dest=out/(key+'.pdf')
            dest.write_bytes(path.read_bytes())
            outputs['public_'+key]=dest
        with duckdb.connect() as con:
            con.read_parquet(list(months.values())).create_view('keys')
            packages = select_packages(con,cfg['audit'])
            relevant = {r['day'][:7] for r in packages+ev['witnesses']}
            caps = [str(reader.file(ref['outputs']['capital_'+m])) for m in sorted(relevant)]
            prices = [str(reader.partition(accepted['monthly'][m]['base_core'],'daily_prices')) for m in sorted(relevant)]
            con.read_parquet(caps).create_view('caps')
            con.read_parquet(prices).project('stock_code,trade_date,close AS core_close').create_view('prices')
            def window(stock,day,span):
                return con.execute("""SELECT c.*,p.core_close FROM caps c LEFT JOIN prices p USING(stock_code,trade_date)
                    WHERE stock_code=? AND trade_date BETWEEN ?::DATE-?::INTEGER AND ?::DATE+?::INTEGER
                    ORDER BY trade_date""",[stock,day,span,day,span]).df()
            for case in packages:
                hist=window(case['stock_code'],case['day'],7)
                spot=hist.loc[hist.trade_date.dt.date.eq(date.fromisoformat(case['day']))]
                case.update(key_found=len(spot)==1,days_in_month_window=len(hist),
                            share_changes=int(hist.total_a_shares.dropna().diff().dropna().ne(0).sum()),
                            distinct_ids=int(hist.security_id.nunique()),
                            finite_shares=int(spot.total_a_shares.count()),observed_close=int(spot.core_close.count()),
                            quote_agrees=bool(len(spot)==1 and spot.close.notna().all() and spot.close.eq(spot.core_close).all()),
                            known_at_rows=int(spot.available_at.count()),pit_flags=int(spot.pit_verified.sum()),
                            mixed_reference=bool(spot.mixed_share_classes.fillna(False).any()) if len(spot) else None)
            witnesses=[]
            for row in ev['witnesses']:
                spot=window(row['symbol'],row['day'],0)
                status=accepted_witness(row,spot,ev['documents'])
                observed=spot.iloc[0] if len(spot)==1 else None
                single=(status=='event_verified_reconstruction' and row['share_scope']=='single_A'
                        and observed.total_shares==observed.total_a_shares)
                doc=ev['documents'][row['share_doc']]
                witnesses.append(dict(stock_code=row['symbol'],trade_date=date.fromisoformat(row['day']),
                    status=status,doc=row['share_doc'],source_sha=doc['sha256'],public_day=doc['public_day'],
                    scope=row['share_scope'],single_common=single,equity_period=row.get('equity_period'),
                    equity_digest=row.get('rounded_parent_cny_sha'),equity_proof=row.get('equity_doc'),
                    nonordinary_ttm_distribution_verified=False))
        outputs.update(packages=out/'sample.parquet',witnesses=out/'admitted_dates.parquet',review=out/'review.json')
        parquet_new(pd.DataFrame(packages),outputs['packages'])
        parquet_new(pd.DataFrame(witnesses),outputs['witnesses'])
        json_new(outputs['review'],dict(ifind=probe,requests=dict(ifind=calls,public_pdfs=len(official_files),
            panda=0,csmar=0),industry=industry_checks(reader),parent_qualification=ref['qualification'],
            admitted_witnesses=sum(r['status']=='event_verified_reconstruction' for r in witnesses),
            broad_shares='retrospective_exposure_only',industry_use='not_run_no_versioned_public_clock',
            retrieved_capital=ref['created_at'],release_scope='exact supported event days only'))
        return outputs,dict(packages=len(packages),ordinary=24,targeted=12)
    with exclusive_file_lock(settings.state/'style-market-v1.lock'):
        checkpoint(settings,reader,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
